#!/usr/bin/env bash
# Read-only health check for imessage-box: host capabilities, disk, install stage,
# networking, ports, VM/service, guest SSH, BlueBubbles API, sign-in and Private API.
#   ./doctor.sh          run all applicable checks with short remedies
#   ./doctor.sh --help   show this help
# Exit status: 0 all checks passed, 1 failures found, 2 warnings only (e.g. not signed in).
set -uo pipefail
. "$(dirname "$0")/lib/common.sh"

for a in "$@"; do
  case "$a" in
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) die "unknown option: $a (see --help)" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
STATUS_SH="${DOCTOR_STATUS_SH:-$SCRIPT_DIR/status.sh}"
INSTALL_SH="${DOCTOR_INSTALL_SH:-$SCRIPT_DIR/install.sh}"
KVM_DEV="${DOCTOR_KVM_DEV:-/dev/kvm}"
CPUINFO_FILE="${DOCTOR_CPUINFO:-/proc/cpuinfo}"
KVM_IGNORE_MSRS="${DOCTOR_KVM_IGNORE_MSRS:-/sys/module/kvm/parameters/ignore_msrs}"
KVM_REPORT_MSRS="${DOCTOR_KVM_REPORT_MSRS:-/sys/module/kvm/parameters/report_ignored_msrs}"
SSH_TIMEOUT="${DOCTOR_SSH_TIMEOUT:-5}"

if [[ -t 1 ]]; then
  O_G=$'\e[32m' O_Y=$'\e[33m' O_R=$'\e[31m' O_D=$'\e[2m' O_0=$'\e[0m'
else
  O_G='' O_Y='' O_R='' O_D='' O_0=''
fi

PASSES=0 WARNS=0 FAILS=0

pass() { PASSES=$((PASSES + 1)); printf '%s[PASS]%s %-12s %s\n' "$O_G" "$O_0" "$1" "$2"; }
warn_c() {
  WARNS=$((WARNS + 1))
  printf '%s[WARN]%s %-12s %s\n' "$O_Y" "$O_0" "$1" "$2"
  [[ -n "${3:-}" ]] && printf '       remedy: %s\n' "$3"
}
fail_c() {
  FAILS=$((FAILS + 1))
  printf '%s[FAIL]%s %-12s %s\n' "$O_R" "$O_0" "$1" "$2"
  [[ -n "${3:-}" ]] && printf '       remedy: %s\n' "$3"
}
skip_c() { printf '%s[SKIP]%s %-12s %s\n' "$O_D" "$O_0" "$1" "$2"; }

# Strip ANSI/OSC escapes, control chars, emails, URIs and secret-like key=value pairs.
sanitize() {
  local s="$1"
  s="$(printf '%s' "$s" | LC_ALL=C tr '\r\n\t' '   ' | LC_ALL=C sed -E \
    -e $'s#\033\\][^\007\033]*(\007|\033\\\\)##g' \
    -e $'s#\033\\[[0-?]*[ -/]*[@-~]##g' \
    -e 's#[A-Za-z][A-Za-z0-9+.-]*://[^[:space:]]+#[redacted-url]#g' \
    -e 's/([Bb]earer|[Bb]asic)[[:space:]]+[^[:space:],;)]+/\1 [redacted]/g' \
    -e 's/(^|[[:space:]])(-u|--user)[[:space:]]+[^[:space:]]+/\1\2 [redacted]/g' \
    -e 's/([A-Za-z0-9_-]*([Pp]assword|[Pp]asswd|PASSWORD|PASSWD|[Tt]oken|TOKEN|[Ss]ecret|SECRET|[Aa]pi[_-]?[Kk]ey|API[_-]?KEY|[Aa]uthorization|AUTHORIZATION|[Cc]ookie|COOKIE))[[:space:]]*[=:][[:space:]]*[^[:space:],;)]+/\1=[redacted]/g' \
    -e 's/(^|[^A-Za-z0-9_])(([A-Za-z0-9_-]*[_-])?[Pp][Ww])[[:space:]]*[=:][[:space:]]*[^[:space:],;)]+/\1\2=[redacted]/g' \
    -e 's/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/[redacted-email]/g' \
    | LC_ALL=C tr -d '\000-\037\177' \
    | LC_ALL=C sed -E 's/  +/ /g; s/^ //; s/ $//')"
  if (( ${#s} > 140 )); then s="${s:0:137}..."; fi
  printf '%s' "$s"
}

is_uint() { [[ "$1" =~ ^[0-9]+$ ]]; }

fmt_bytes() {
  local b="$1"
  if ! is_uint "$b"; then echo "?"; return; fi
  if (( b >= 1073741824 )); then
    printf '%d GB' "$(( (b + 536870912) / 1073741824 ))"
  else
    printf '%d MB' "$(( (b + 524288) / 1048576 ))"
  fi
}

is_public_ipv4() {
  local ip="$1" a b c d
  [[ "$ip" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)\.([0-9]+)$ ]] || return 1
  a="${BASH_REMATCH[1]}" b="${BASH_REMATCH[2]}" c="${BASH_REMATCH[3]}" d="${BASH_REMATCH[4]}"
  (( a <= 255 && b <= 255 && c <= 255 && d <= 255 )) || return 1
  (( a == 0 || a == 10 || a == 127 )) && return 1
  (( a == 100 && b >= 64 && b <= 127 )) && return 1
  (( a == 169 && b == 254 )) && return 1
  (( a == 172 && b >= 16 && b <= 31 )) && return 1
  (( a == 192 && b == 168 )) && return 1
  return 0
}

# ------------------------------------------------------------------ status JSON
ST_OK=0
ST_EXIT_CODE=""
ST_VM_RUNNING="" ST_VM_PID="" ST_VM_UPTIME="" ST_VM_RSS_MB="" ST_VM_CPU_PERCENT=""
ST_DISK_OVERLAY_BYTES="" ST_DISK_BASE_BYTES=""
ST_SVC_ACTIVE="" ST_SVC_ENABLED=""
ST_BB_INSTALLED="" ST_BB_REACHABLE="" ST_BB_VERSION="" ST_BB_OS_VERSION=""
ST_BB_PRIVATE_API="" ST_BB_HELPER_CONNECTED="" ST_BB_SIGNED_IN=""
ST_VNC_ENABLED=""

assign_status_kv() {
  local k="$1" v="$2"
  case "$k" in
    ST_VM_RUNNING) ST_VM_RUNNING="$v" ;;
    ST_VM_PID) ST_VM_PID="$v" ;;
    ST_VM_UPTIME) ST_VM_UPTIME="$v" ;;
    ST_VM_RSS_MB) ST_VM_RSS_MB="$v" ;;
    ST_VM_CPU_PERCENT) ST_VM_CPU_PERCENT="$v" ;;
    ST_DISK_OVERLAY_BYTES) ST_DISK_OVERLAY_BYTES="$v" ;;
    ST_DISK_BASE_BYTES) ST_DISK_BASE_BYTES="$v" ;;
    ST_SVC_ACTIVE) ST_SVC_ACTIVE="$v" ;;
    ST_SVC_ENABLED) ST_SVC_ENABLED="$v" ;;
    ST_BB_INSTALLED) ST_BB_INSTALLED="$v" ;;
    ST_BB_REACHABLE) ST_BB_REACHABLE="$v" ;;
    ST_BB_VERSION) ST_BB_VERSION="$v" ;;
    ST_BB_OS_VERSION) ST_BB_OS_VERSION="$v" ;;
    ST_BB_PRIVATE_API) ST_BB_PRIVATE_API="$v" ;;
    ST_BB_HELPER_CONNECTED) ST_BB_HELPER_CONNECTED="$v" ;;
    ST_BB_SIGNED_IN) ST_BB_SIGNED_IN="$v" ;;
    ST_VNC_ENABLED) ST_VNC_ENABLED="$v" ;;
    ST_EXIT_CODE) ST_EXIT_CODE="$v" ;;
  esac
}

parse_status_json_py() {
  local raw="$1" parsed k v
  parsed="$(python3 - "$raw" <<'PY' 2>/dev/null
import json, sys
try:
    d = json.loads(sys.argv[1])
except Exception:
    sys.exit(1)
if not isinstance(d, dict) or d.get("schema") != 1:
    sys.exit(1)
def b(x): return "true" if x is True else ("false" if x is False else "")
def n(x): return "" if x is None or isinstance(x, bool) else str(x)
def s(x):
    if x is None or isinstance(x, bool): return ""
    return str(x).replace("\n", " ").replace("\r", " ")[:64]
vm = d.get("vm") if isinstance(d.get("vm"), dict) else {}
dk = d.get("disk") if isinstance(d.get("disk"), dict) else {}
sv = d.get("service") if isinstance(d.get("service"), dict) else {}
bb = d.get("bluebubbles") if isinstance(d.get("bluebubbles"), dict) else {}
vn = d.get("vnc") if isinstance(d.get("vnc"), dict) else {}
for k, v in (
    ("ST_VM_RUNNING", b(vm.get("running"))),
    ("ST_VM_PID", n(vm.get("pid"))),
    ("ST_VM_UPTIME", s(vm.get("uptime"))),
    ("ST_VM_RSS_MB", n(vm.get("rss_mb"))),
    ("ST_VM_CPU_PERCENT", n(vm.get("cpu_percent"))),
    ("ST_DISK_OVERLAY_BYTES", n(dk.get("overlay_bytes"))),
    ("ST_DISK_BASE_BYTES", n(dk.get("base_bytes"))),
    ("ST_SVC_ACTIVE", b(sv.get("active"))),
    ("ST_SVC_ENABLED", b(sv.get("enabled"))),
    ("ST_BB_INSTALLED", b(bb.get("installed"))),
    ("ST_BB_REACHABLE", b(bb.get("reachable"))),
    ("ST_BB_VERSION", s(bb.get("version"))),
    ("ST_BB_OS_VERSION", s(bb.get("os_version"))),
    ("ST_BB_PRIVATE_API", b(bb.get("private_api"))),
    ("ST_BB_HELPER_CONNECTED", b(bb.get("helper_connected"))),
    ("ST_BB_SIGNED_IN", b(bb.get("signed_in"))),
    ("ST_VNC_ENABLED", b(vn.get("enabled"))),
    ("ST_EXIT_CODE", n(d.get("exit_code"))),
):
    print(f"{k}={v}")
PY
)" || return 1
  while IFS='=' read -r k v; do
    assign_status_kv "$k" "$v"
  done <<< "$parsed"
}

collect_status() {
  local raw
  if have python3 && [[ -x "$STATUS_SH" ]]; then
    raw="$(BOX_CONF="$BOX_CONF" STATE_DIR="$STATE_DIR" "$STATUS_SH" --json --fast 2>/dev/null || true)"
    if [[ -n "$raw" ]] && parse_status_json_py "$raw"; then ST_OK=1; return 0; fi
    fail_c status "could not read box status" "run ./status.sh --json --fast for details"
  else
    fail_c status "python3 or status.sh is missing" "install python3 and check the project checkout"
  fi
}

# ------------------------------------------------------------------ lifecycle
INSTALL_STATE=uninstalled
has_progress_markers() {
  local m
  for m in vm-built stage1-started macos-installed provisioned firstboot snapshot; do
    is_done "$m" && return 0
  done
  return 1
}

detect_lifecycle() {
  if is_done firstboot; then
    INSTALL_STATE=installed
  elif has_progress_markers || { [[ -s "$EVENTS" ]] && ! grep -qE '^[^ ]+ firstboot-done( |$)' "$EVENTS" 2>/dev/null; }; then
    INSTALL_STATE=incomplete
  elif [[ "$ST_VM_RUNNING" == true || "$ST_BB_INSTALLED" == true || -f "$VMD/disk.qcow2" || -f "$VMD/base.qcow2" ]]; then
    INSTALL_STATE=installed
  else
    INSTALL_STATE=uninstalled
  fi
}

# ------------------------------------------------------------------ config
server_url_error() {
  local u="$1" rest authority host port=""
  if [[ "$u" == *[[:space:][:cntrl:]]* || "$u" == *\"* || "$u" == *"'"* ]]; then
    echo "contains invalid characters"; return 0
  fi
  case "${u,,}" in
    http://*|https://*) ;;
    *) echo "must start with http:// or https://"; return 0 ;;
  esac
  if [[ "$u" == *"?"* || "$u" == *"#"* ]]; then
    echo "must not include a query string or fragment"; return 0
  fi
  rest="${u#*://}"
  authority="${rest%%[/?#]*}"
  if [[ -z "$authority" ]]; then echo "is missing a hostname"; return 0; fi
  if [[ "$authority" == *@* ]]; then echo "must not include embedded credentials"; return 0; fi
  if [[ "$authority" =~ ^\[([0-9A-Fa-f:.%]+)\](:([0-9]*))?$ ]]; then
    host="${BASH_REMATCH[1]}"
    port="${BASH_REMATCH[3]:-}"
  elif [[ "$authority" == \[* ]]; then
    echo "has an invalid IPv6 host"; return 0
  elif [[ "$authority" =~ ^([^:]+):([0-9]*)$ ]]; then
    host="${BASH_REMATCH[1]}"
    port="${BASH_REMATCH[2]}"
  elif [[ "$authority" == *:* ]]; then
    echo "has an invalid host or port"; return 0
  else
    host="$authority"
  fi
  if [[ -z "$host" ]]; then echo "is missing a hostname"; return 0; fi
  if [[ "$authority" == *: && -z "$port" ]]; then echo "has an empty port"; return 0; fi
  if [[ -n "$port" ]]; then
    if [[ ! "$port" =~ ^[1-9][0-9]{0,4}$ ]] || (( port > 65535 )); then
      echo "port must be between 1 and 65535"; return 0
    fi
  fi
  return 1
}

check_config() {
  local errs=() url_err=""
  is_uint "$VNC_PORT" && (( VNC_PORT >= 5900 && VNC_PORT <= 5999 )) || errs+=("VNC_PORT=$VNC_PORT (must be 5900-5999)")
  is_uint "$BB_PORT" && (( BB_PORT >= 1 && BB_PORT <= 65535 )) || errs+=("BB_PORT=$BB_PORT (must be 1-65535)")
  is_uint "$SSH_PORT" && (( SSH_PORT >= 1 && SSH_PORT <= 65535 )) || errs+=("SSH_PORT=$SSH_PORT (must be 1-65535)")
  is_uint "$PROV_PORT" && (( PROV_PORT >= 1 && PROV_PORT <= 65535 )) || errs+=("PROV_PORT=$PROV_PORT (must be 1-65535)")
  is_uint "$CPUS" && (( CPUS >= 1 )) || errs+=("CPUS=$CPUS (must be >= 1)")
  is_uint "$RAM_MB" && (( RAM_MB >= 2048 )) || errs+=("RAM_MB=$RAM_MB (must be >= 2048)")
  [[ "$DISK_BUS" == nvme || "$DISK_BUS" == sata ]] || errs+=("DISK_BUS=$DISK_BUS (must be nvme or sata)")
  [[ "$VNC_MODE" == ondemand || "$VNC_MODE" == always ]] || errs+=("VNC_MODE=$VNC_MODE (must be ondemand or always)")
  [[ "$SIP" == off || "$SIP" == on ]] || errs+=("SIP=$SIP (must be off or on)")
  [[ "$PRIVATE_API" == 0 || "$PRIVATE_API" == 1 ]] || errs+=("PRIVATE_API=$PRIVATE_API (must be 0 or 1)")
  if [[ -n "$SERVER_URL" ]]; then
    if url_err="$(server_url_error "$SERVER_URL")"; then
      errs+=("SERVER_URL $url_err")
    fi
  fi
  if [[ -n "$MEM_HIGH_MB" && ! "$MEM_HIGH_MB" =~ ^[1-9][0-9]*$ ]]; then
    errs+=("MEM_HIGH_MB=$MEM_HIGH_MB (must be a positive integer in MB)")
  fi
  if [[ -n "$MEM_MAX_MB" && ! "$MEM_MAX_MB" =~ ^[1-9][0-9]*$ ]]; then
    errs+=("MEM_MAX_MB=$MEM_MAX_MB (must be a positive integer in MB)")
  fi
  if [[ -n "$MEM_SWAP_MAX_MB" ]] && ! is_uint "$MEM_SWAP_MAX_MB"; then
    errs+=("MEM_SWAP_MAX_MB=$MEM_SWAP_MAX_MB (must be a non-negative integer in MB)")
  fi
  if [[ -n "$CPU_QUOTA" && ! "$CPU_QUOTA" =~ ^[1-9][0-9]*%$ ]]; then
    errs+=("CPU_QUOTA=$CPU_QUOTA (must be a positive percentage, e.g. 170%)")
  fi
  if [[ -n "$IO_WEIGHT" ]] && { [[ ! "$IO_WEIGHT" =~ ^[1-9][0-9]{0,4}$ ]] || (( IO_WEIGHT > 10000 )); }; then
    errs+=("IO_WEIGHT=$IO_WEIGHT (must be an integer 1-10000)")
  fi
  if [[ -n "$OOM_SCORE_ADJUST" ]]; then
    local oom="${OOM_SCORE_ADJUST#-}"
    if [[ ! "$OOM_SCORE_ADJUST" =~ ^-?[0-9]{1,4}$ ]] || (( 10#$oom > 1000 )); then
      errs+=("OOM_SCORE_ADJUST=$OOM_SCORE_ADJUST (must be an integer -1000..1000)")
    fi
  fi
  if [[ -n "$NICE" ]]; then
    local nice_abs="${NICE#-}"
    if [[ ! "$NICE" =~ ^-?[0-9]{1,2}$ ]]; then
      errs+=("NICE=$NICE (must be an integer -20..19)")
    elif [[ "$NICE" == -* ]]; then
      (( 10#$nice_abs > 20 )) && errs+=("NICE=$NICE (must be an integer -20..19)")
    elif (( 10#$nice_abs > 19 )); then
      errs+=("NICE=$NICE (must be an integer -20..19)")
    fi
  fi
  if (( ${#errs[@]} )); then
    local cfg_remedy="fix box.conf and run ./vm.sh apply-config"
    [[ "$INSTALL_STATE" == uninstalled ]] && cfg_remedy="fix box.conf before running ./install.sh"
    fail_c config "invalid configuration: ${errs[*]}" "$cfg_remedy"
  fi
  if [[ "$PRIVATE_API" == 1 && "$SIP" == on ]]; then
    local sip_remedy="set PRIVATE_API=0 in box.conf (or rebuild with SIP=off)"
    [[ "$INSTALL_STATE" == uninstalled ]] && sip_remedy="set PRIVATE_API=0 or SIP=off in box.conf before running ./install.sh"
    warn_c config "PRIVATE_API=1 requires SIP=off; Private API cannot work while SIP=on" "$sip_remedy"
  fi
}

# ------------------------------------------------------------------ host
PREFLIGHT_RAN=0

check_host_via_installer() {
  local out rc=0 line clean found_issue=0
  out="$(BOX_CONF="$BOX_CONF" STATE_DIR="$STATE_DIR" "$INSTALL_SH" --check 2>&1)" || rc=$?
  PREFLIGHT_RAN=1
  while IFS= read -r line; do
    clean="$(sanitize "$line")"
    clean="$(printf '%s' "$clean" | sed -E 's/^[0-9]{2}:[0-9]{2}:[0-9]{2} //')"
    if [[ "$clean" == ERROR:* ]]; then
      [[ "$clean" == *"host checks found problems"* ]] && continue
      found_issue=1
      fail_c host "${clean#ERROR: }" "resolve the preflight error above, then re-run ./install.sh --check"
    elif [[ "$clean" == WARN:* ]]; then
      [[ "$clean" == *"PRIVATE_API=1 requires SIP=off"* ]] && continue
      found_issue=1
      if [[ "$clean" == *"is untested"* ]]; then
        warn_c host "${clean#WARN: }" "adjust box.conf if needed"
      else
        fail_c host "${clean#WARN: }" "resolve the preflight warning above, then re-run ./install.sh --check"
      fi
    elif [[ "$clean" == *"missing host tools ("* ]]; then
      warn_c host-tools "$clean" "run ./install.sh to install missing packages (or install manually)"
    fi
  done <<< "$out"
  if (( rc == 0 )); then
    pass host "host preflight passed (via install.sh --check)"
  elif (( ! found_issue )); then
    fail_c host "install.sh --check failed (exit $rc)" "run ./install.sh --check directly for details"
  fi
}

check_host_runtime() {
  local os arch flags="" virt="" kvm_mod="kvm_intel"
  os="$(uname -s 2>/dev/null || echo unknown)"
  arch="$(uname -m 2>/dev/null || echo unknown)"
  if [[ "$os" != Linux || "$arch" != x86_64 ]]; then
    fail_c host "requires Linux on x86_64 (found $os $arch)" "run imessage-box on an x86_64 Linux host"
  else
    if [[ -r "$CPUINFO_FILE" ]]; then
      flags="$(grep -m1 '^flags' "$CPUINFO_FILE" 2>/dev/null || true)"
      have systemd-detect-virt && virt="$(systemd-detect-virt 2>/dev/null || true)"
      if ! grep -qwE 'vmx|svm' <<< "$flags"; then
        if [[ -n "$virt" && "$virt" != none ]]; then
          fail_c host "CPU lacks VT-x/AMD-V inside $virt VM" "enable nested virtualization in your hypervisor/cloud"
        else
          fail_c host "CPU lacks Intel VT-x or AMD-V" "enable virtualization in BIOS/UEFI"
        fi
      elif ! grep -qw avx2 <<< "$flags"; then
        fail_c host "CPU lacks AVX2 (required by macOS Ventura)" "use an x86_64 CPU with AVX2 (Haswell/Ryzen+)"
      else
        grep -qw vmx <<< "$flags" || kvm_mod="kvm_amd"
        if [[ ! -e "$KVM_DEV" ]]; then
          fail_c host "$KVM_DEV is missing" "load KVM with 'sudo modprobe $kvm_mod' (or enable nested virt)"
        elif [[ ! ( -r "$KVM_DEV" && -w "$KVM_DEV" ) ]]; then
          fail_c host "no read/write access to $KVM_DEV" "run 'sudo usermod -aG kvm $(id -un)' (re-login) or 'sudo setfacl -m u:$(id -un):rw $KVM_DEV'"
        else
          pass host "Linux x86_64, KVM accessible, VT-x/AMD-V and AVX2 present"
        fi
      fi
    else
      warn_c host "cannot read $CPUINFO_FILE to verify CPU flags" "check /proc/cpuinfo permissions"
    fi
  fi

  if [[ -r "$KVM_IGNORE_MSRS" ]]; then
    local ig rep=""
    ig="$(cat "$KVM_IGNORE_MSRS" 2>/dev/null || true)"
    [[ -r "$KVM_REPORT_MSRS" ]] && rep="$(cat "$KVM_REPORT_MSRS" 2>/dev/null || true)"
    if [[ "$ig" != Y && "$ig" != 1 ]]; then
      warn_c kvm-msrs "kvm ignore_msrs is not enabled ($ig)" \
        "re-run ./install.sh or set 'options kvm ignore_msrs=1 report_ignored_msrs=0' in /etc/modprobe.d/imessage-box-kvm.conf"
    elif [[ "$rep" == Y || "$rep" == 1 ]]; then
      warn_c kvm-msrs "kvm report_ignored_msrs is enabled (may spam dmesg)" \
        "set report_ignored_msrs=0 in /etc/modprobe.d/imessage-box-kvm.conf"
    else
      pass kvm-msrs "ignore_msrs enabled, report_ignored_msrs disabled"
    fi
  fi

  local c req_missing=() opt_missing=()
  for c in qemu-system-x86_64 qemu-img python3 curl; do
    have "$c" || req_missing+=("$c")
  done
  if [[ "$INSTALL_STATE" == incomplete ]]; then
    for c in mcopy git ssh-keygen; do
      have "$c" || req_missing+=("$c")
    done
  fi
  for c in ssh ss ip; do
    have "$c" || opt_missing+=("$c")
  done
  if (( ${#req_missing[@]} )); then
    fail_c host-tools "missing required tools: ${req_missing[*]}" "install missing packages or re-run ./install.sh"
  fi
  if (( ${#opt_missing[@]} )); then
    warn_c host-tools "missing helper tools: ${opt_missing[*]}" "install openssh client and iproute2 for full checks"
  fi
  if (( ! ${#req_missing[@]} && ! ${#opt_missing[@]} )); then
    pass host-tools "required host tools installed"
  fi

  if have qemu-system-x86_64; then
    local devs missing_devs=()
    devs="$(qemu-system-x86_64 -device help 2>/dev/null || true)"
    grep -q '"isa-applesmc"' <<< "$devs" || missing_devs+=("isa-applesmc")
    grep -q '"vmware-svga"' <<< "$devs" || missing_devs+=("vmware-svga")
    if [[ "$DISK_BUS" == nvme ]]; then
      grep -q '"nvme"' <<< "$devs" || missing_devs+=("nvme")
    fi
    if (( ${#missing_devs[@]} )); then
      fail_c qemu-devices "QEMU missing required devices: ${missing_devs[*]}" \
        "install upstream QEMU (not RHEL/CentOS qemu-kvm), or set DISK_BUS=sata if only nvme is missing"
    else
      pass qemu-devices "QEMU supports isa-applesmc, vmware-svga${DISK_BUS:+ ($DISK_BUS)}"
    fi
  fi
}

# ------------------------------------------------------------------ disk
get_free_gb() {
  local dir="$1" kb=""
  if have df; then
    kb="$(df -P -k "$dir" 2>/dev/null | awk 'NR==2{print $4}')"
    if is_uint "$kb"; then echo "$(( kb / 1024 / 1024 ))"; return 0; fi
  fi
  if have python3; then
    python3 - "$dir" <<'PY' 2>/dev/null
import os, sys
st = os.statvfs(sys.argv[1])
print((st.f_bavail * st.f_frsize) // (1024 ** 3))
PY
    return $?
  fi
  return 1
}

check_disk() {
  local check_dir="$STATE_DIR" free_gb=""
  while [[ ! -d "$check_dir" && "$check_dir" != / ]]; do check_dir="$(dirname "$check_dir")"; done
  free_gb="$(get_free_gb "$check_dir" || true)"

  if [[ "$INSTALL_STATE" == uninstalled && "$PREFLIGHT_RAN" == 1 ]]; then
    return 0
  fi

  if ! is_uint "$free_gb"; then
    warn_c disk "cannot determine free disk space under $check_dir (df and python3 unavailable)" \
      "install coreutils (df) or python3"
  elif [[ "$INSTALL_STATE" != installed ]] && ! is_done macos-installed; then
    local peak_gb=32 used_gb=0 need_gb kb
    if [[ "$DISK_BUS" == nvme ]]; then
      [[ "$SNAPSHOT" != 1 || "$COMPRESS_BASE" != 1 ]] && peak_gb=30
    else
      peak_gb=45
      [[ "$SNAPSHOT" != 1 || "$COMPRESS_BASE" != 1 ]] && peak_gb=40
    fi
    if have du; then
      if [[ -f "$VMD/disk.qcow2" ]]; then
        kb="$(du -k "$VMD/disk.qcow2" 2>/dev/null | cut -f1)"
        is_uint "$kb" && used_gb=$(( used_gb + kb / 1024 / 1024 ))
      fi
      if [[ -f "$VMD/base.qcow2" ]]; then
        kb="$(du -k "$VMD/base.qcow2" 2>/dev/null | cut -f1)"
        is_uint "$kb" && used_gb=$(( used_gb + kb / 1024 / 1024 ))
      fi
    fi
    need_gb=$(( peak_gb - used_gb ))
    (( need_gb < 5 )) && need_gb=5
    if (( free_gb < need_gb )); then
      fail_c disk "${free_gb} GB free under state filesystem (install needs ~${need_gb} GB more)" \
        "free disk space or set STATE_DIR in box.conf"
    else
      pass disk "${free_gb} GB free under state filesystem (install needs ~${need_gb} GB)"
    fi
  else
    local details=""
    if is_uint "$ST_DISK_OVERLAY_BYTES"; then
      details="overlay $(fmt_bytes "$ST_DISK_OVERLAY_BYTES")"
      is_uint "$ST_DISK_BASE_BYTES" && details+=", base $(fmt_bytes "$ST_DISK_BASE_BYTES")"
    fi
    if (( free_gb < 2 )); then
      fail_c disk "only ${free_gb} GB free under state filesystem${details:+ ($details)}" \
        "free host disk space or run ./vm.sh compact"
    elif (( free_gb < 5 )); then
      warn_c disk "low free space (${free_gb} GB free${details:+; $details})" \
        "free host disk space or run ./vm.sh compact"
    else
      pass disk "${free_gb} GB free${details:+ ($details)}"
    fi
    if is_uint "$ST_DISK_BASE_BYTES" && is_uint "$ST_DISK_OVERLAY_BYTES" && (( ST_DISK_OVERLAY_BYTES >= 10737418240 )); then
      warn_c disk-overlay "overlay image is $(fmt_bytes "$ST_DISK_OVERLAY_BYTES") on top of base image" \
        "run ./vm.sh compact to reclaim sparse space"
    fi
  fi

  if [[ "$INSTALL_STATE" == installed && ! -f "$VMD/disk.qcow2" && -z "$ST_DISK_OVERLAY_BYTES" ]]; then
    fail_c disk-image "VM disk image is missing ($VMD/disk.qcow2)" "restore from backup or re-run ./install.sh"
  fi
  local leftovers=() f
  for f in "$VMD/base.qcow2.tmp" "$VMD/disk.qcow2.new" "$VMD/disk.compact.qcow2" "$VMD"/oc.*.raw; do
    [[ -e "$f" ]] && leftovers+=("$(basename "$f")")
  done
  if (( ${#leftovers[@]} )); then
    warn_c disk-temp "leftover temporary image files found (${leftovers[*]})" \
      "re-run ./install.sh or ./vm.sh compact to clean up"
  fi
}

# ------------------------------------------------------------------ install stage & guest events
check_install_stage() {
  if [[ -f "$STATE_DIR/install.lock" ]] && have flock; then
    if ! flock -s -n 9 9<"$STATE_DIR/install.lock" 2>/dev/null; then
      warn_c install-lock "install.lock is held by an active process" "wait for ./install.sh to finish"
    fi
  fi

  local last_ev="" last_msg="" cur_err_ev="" cur_err_msg="" perm_manual=0
  if [[ -r "$EVENTS" ]]; then
    local line ev msg
    while IFS= read -r line; do
      [[ -n "$line" ]] || continue
      read -r _ ev msg <<< "$line"
      [[ -n "$ev" ]] || continue
      last_ev="$ev"
      last_msg="$(sanitize "${msg:-}")"
      case "$ev" in
        stage1-start|stage2-start|firstboot-start|stage2-done|firstboot-done)
          cur_err_ev=""; cur_err_msg="" ;;
        *-error)
          cur_err_ev="$ev"; cur_err_msg="$last_msg" ;;
      esac
      case "$ev" in
        stage2-done|firstboot-start|permissions) perm_manual=0 ;;
        permissions-manual) perm_manual=1 ;;
      esac
    done < "$EVENTS"
  fi

  case "$INSTALL_STATE" in
    uninstalled)
      fail_c install "not installed yet" "run ./install.sh"
      ;;
    incomplete)
      local stage="vm-build" remedy="re-run ./install.sh to resume"
      if ! is_done vm-built; then
        stage="vm-build (downloads/OpenCore)"
      elif ! is_done macos-installed; then
        stage="stage1 (macOS install)"
        remedy="re-run ./install.sh to resume (inspect state/logs/guest-events.log and state/shots/)"
      elif ! is_done provisioned; then
        stage="stage2 (offline user/SSH provisioning)"
        remedy="re-run ./install.sh to retry stage2"
      else
        stage="firstboot (BlueBubbles setup)"
        remedy="re-run ./install.sh (or inspect /Library/imessage-box/firstboot.log via ./vm.sh ssh)"
      fi
      local ev_note=""
      if [[ -n "$cur_err_ev" ]]; then
        ev_note="; guest error ${cur_err_ev}${cur_err_msg:+: $cur_err_msg}"
      elif [[ -n "$last_ev" ]]; then
        ev_note="; last guest event: ${last_ev}"
      fi
      fail_c install "incomplete at ${stage}${ev_note}" "$remedy"
      ;;
    installed)
      if [[ "$SNAPSHOT" == 1 ]] && is_done firstboot && ! is_done snapshot && [[ ! -f "$VMD/base.qcow2" && -z "$ST_DISK_BASE_BYTES" ]]; then
        warn_c install "installed, but clean base snapshot not created" "re-run ./install.sh to finish snapshot"
      else
        pass install "complete"
      fi
      if [[ -r "$VMD/boot-mode" ]]; then
        local bm
        bm="$(tr -d '[:space:]' < "$VMD/boot-mode" 2>/dev/null || true)"
        if [[ -n "$bm" && "$bm" != run ]]; then
          warn_c boot-mode "boot-mode is '$bm' instead of 'run'" "re-run ./install.sh or restart in run mode"
        fi
      fi
      if (( perm_manual )); then
        warn_c permissions "firstboot reported manual macOS permissions needed (SIP was on)" \
          "run ./vm.sh vnc on and grant BlueBubbles Full Disk Access"
      fi
      ;;
  esac
}

# ------------------------------------------------------------------ network
check_network() {
  if [[ "$INSTALL_STATE" == uninstalled && "$PREFLIGHT_RAN" == 1 ]]; then
    if [[ "$BIND_ADDR" == 0.0.0.0 ]]; then
      warn_c network "BIND_ADDR is 0.0.0.0 (all interfaces)" \
        "prefer 127.0.0.1 or a Tailscale IP in box.conf"
    fi
    return 0
  fi
  if [[ "$BIND_ADDR" == 0.0.0.0 ]]; then
    warn_c network "BIND_ADDR is 0.0.0.0 (listens on all interfaces)" \
      "set BIND_ADDR to 127.0.0.1 or your Tailscale IP in box.conf and run ./vm.sh apply-config"
  elif ! have ip; then
    warn_c network "'ip' command missing; cannot verify BIND_ADDR $BIND_ADDR" "install iproute2"
  elif ! bind_addr_assigned "$BIND_ADDR"; then
    fail_c network "BIND_ADDR $BIND_ADDR is not on any local interface" \
      "check 'ip -br addr' (or tailscale status), or update BIND_ADDR in box.conf"
  elif is_public_ipv4 "$BIND_ADDR"; then
    warn_c network "BIND_ADDR $BIND_ADDR appears public (ensure port $BB_PORT is firewalled)" \
      "prefer 127.0.0.1 or a Tailscale/private IP in box.conf"
  else
    pass network "BIND_ADDR $BIND_ADDR assigned locally"
  fi
}

# ------------------------------------------------------------------ ports
# Returns: 0 = listening (and matches VM pid if shown), 1 = not listening, 2 = held by another PID.
check_vm_listener() {
  local addr="$1" port="$2" esc="${1//./\\.}" lines=""
  lines="$(ss -Hltnp "sport = :$port" 2>/dev/null || true)"
  if [[ -z "$lines" ]]; then
    lines="$(ss -Hltn "sport = :$port" 2>/dev/null || true)"
  fi
  local re="^(\[?${esc}\]?|0\.0\.0\.0|\*|\[::\]):${port}$"
  local matched="" line col4
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    read -r _ _ _ col4 _ <<< "$line"
    if [[ "$col4" =~ $re ]]; then
      matched+="$line"$'\n'
    fi
  done <<< "$lines"
  [[ -n "$matched" ]] || return 1
  if is_uint "$ST_VM_PID" && grep -qE 'pid=[0-9]+' <<< "$matched"; then
    if ! grep -qE "pid=${ST_VM_PID}([^0-9]|$)" <<< "$matched"; then
      return 2
    fi
  fi
  return 0
}

is_valid_port() {
  local var="$1" port="$2"
  is_uint "$port" || return 1
  if [[ "$var" == VNC_PORT ]]; then
    (( port >= 5900 && port <= 5999 ))
  else
    (( port >= 1 && port <= 65535 ))
  fi
}

check_ports() {
  if [[ "$INSTALL_STATE" == uninstalled && "$PREFLIGHT_RAN" == 1 ]]; then
    return 0
  fi
  if (( ! ST_OK )); then
    skip_c ports "box status unavailable"
    return 0
  fi
  if ! have ss; then
    warn_c ports "'ss' command missing; skipping port checks" "install iproute2"
    return 0
  fi
  if [[ "$ST_VM_RUNNING" == true ]]; then
    local bad=0 active_ports=() st
    if is_valid_port BB_PORT "$BB_PORT"; then
      check_vm_listener "$BIND_ADDR" "$BB_PORT"; st=$?
      if (( st == 1 )); then
        fail_c ports "VM is running but nothing is listening on $BIND_ADDR:$BB_PORT" "restart the VM (./vm.sh restart)"
        bad=1
      elif (( st == 2 )); then
        fail_c ports "$BIND_ADDR:$BB_PORT is held by another process (not VM pid $ST_VM_PID)" \
          "stop the conflicting process or change BB_PORT in box.conf"
        bad=1
      else
        active_ports+=("$BIND_ADDR:$BB_PORT")
      fi
    fi
    if is_valid_port SSH_PORT "$SSH_PORT"; then
      check_vm_listener 127.0.0.1 "$SSH_PORT"; st=$?
      if (( st == 1 )); then
        fail_c ports "VM is running but nothing is listening on 127.0.0.1:$SSH_PORT" "restart the VM (./vm.sh restart)"
        bad=1
      elif (( st == 2 )); then
        fail_c ports "127.0.0.1:$SSH_PORT is held by another process (not VM pid $ST_VM_PID)" \
          "stop the conflicting process or change SSH_PORT in box.conf"
        bad=1
      else
        active_ports+=("127.0.0.1:$SSH_PORT")
      fi
    fi
    if (( ! ${#active_ports[@]} && ! bad )); then
      skip_c ports "port configuration invalid"
    elif (( ! bad )); then
      local joined="${active_ports[0]}"
      (( ${#active_ports[@]} > 1 )) && joined+=" and ${active_ports[1]}"
      pass ports "VM listeners active on $joined"
    fi
    if [[ "$ST_VNC_ENABLED" == true && "$VNC_MODE" == ondemand ]]; then
      warn_c vnc "VNC listener is currently enabled (VNC_MODE=ondemand)" "run ./vm.sh vnc off when finished"
    fi
  else
    local entry var rest addr port busy=0 checked=()
    local specs=("BB_PORT:$BIND_ADDR:$BB_PORT" "SSH_PORT:127.0.0.1:$SSH_PORT")
    if [[ "$VNC_MODE" == always || "$INSTALL_STATE" != installed ]]; then
      specs+=("VNC_PORT:$BIND_ADDR:$VNC_PORT")
    fi
    if [[ "$INSTALL_STATE" != installed ]]; then
      specs+=("PROV_PORT:127.0.0.1:$PROV_PORT")
    fi
    for entry in "${specs[@]}"; do
      var="${entry%%:*}"
      rest="${entry#*:}"
      addr="${rest%:*}"
      port="${rest##*:}"
      is_valid_port "$var" "$port" || continue
      checked+=("$port")
      if ! port_free "$addr" "$port"; then
        fail_c ports "port $addr:$port is already in use" \
          "stop the conflicting process or change $var in box.conf"
        busy=1
      fi
    done
    if (( ! ${#checked[@]} )); then
      skip_c ports "port configuration invalid"
    elif (( ! busy )); then
      pass ports "required ports free (${checked[*]})"
    fi
  fi
}

# ------------------------------------------------------------------ VM & service
check_vm_and_service() {
  if [[ "$INSTALL_STATE" == uninstalled ]]; then
    skip_c vm "not installed yet"
    return 0
  fi
  if (( ! ST_OK )); then
    skip_c vm "box status unavailable"
    return 0
  fi
  if [[ "$ST_VM_RUNNING" == true ]]; then
    local info="$VM_NAME"
    [[ -n "$ST_VM_PID" ]] && info+=", pid $ST_VM_PID"
    [[ -n "$ST_VM_UPTIME" ]] && info+=", up $ST_VM_UPTIME"
    [[ -n "$ST_VM_RSS_MB" ]] && info+=", RSS ${ST_VM_RSS_MB} MB"
    [[ -n "$ST_VM_CPU_PERCENT" ]] && info+=", CPU ${ST_VM_CPU_PERCENT}%"
    pass vm "running ($info)"
    if [[ "$ST_SVC_ENABLED" == true && "$ST_SVC_ACTIVE" == false ]]; then
      warn_c service "$VM_NAME.service is enabled but inactive (VM running outside systemd)" \
        "run ./vm.sh stop && sudo systemctl start $VM_NAME"
    elif [[ "$ST_SVC_ACTIVE" == true ]]; then
      pass service "$VM_NAME.service active (enabled=${ST_SVC_ENABLED:-unknown})"
    fi
    if [[ -d "$VMD" && ! -S "$QMP_SOCK" && -z "$ST_VNC_ENABLED" ]]; then
      warn_c qmp "QMP control socket missing ($QMP_SOCK)" "restart the VM (./vm.sh restart)"
    fi
  elif [[ "$INSTALL_STATE" == incomplete ]]; then
    skip_c vm "not running (install incomplete)"
  else
    local remedy="run ./vm.sh start"
    if [[ "$ST_SVC_ENABLED" == true ]] || { have systemctl && systemctl cat "$VM_NAME.service" >/dev/null 2>&1; }; then
      remedy="run sudo systemctl start $VM_NAME (or check journalctl -u $VM_NAME -n 50)"
    fi
    fail_c vm "not running" "$remedy"
  fi
}

# ------------------------------------------------------------------ guest SSH (strictly read-only)
check_guest_health() {
  local out="$1" key val disk_line="" agent_bb="" agent_ka="" keepalive="" saw_probe=0
  while IFS='=' read -r key val; do
    case "$key" in
      GUEST_PROBE) saw_probe=1 ;;
      GUEST_DISK) disk_line="$val" ;;
      GUEST_AGENT)
        case "$val" in
          bluebubbles:*) agent_bb="${val#*:}" ;;
          keepalive:*) agent_ka="${val#*:}" ;;
        esac
        ;;
      GUEST_KEEPALIVE) keepalive="$val" ;;
    esac
  done <<< "$out"
  if (( ! saw_probe )); then
    warn_c guest-health "guest probe returned no data over SSH" \
      "inspect the guest with ./vm.sh ssh or ./vm.sh vnc on"
    return 0
  fi

  if [[ -z "$disk_line" || "$disk_line" == err ]]; then
    warn_c guest-disk "cannot determine free space on /System/Volumes/Data" \
      "inspect the guest with ./vm.sh ssh 'df -h /System/Volumes/Data'"
  else
    local total used avail
    read -r total used avail <<< "$disk_line"
    if is_uint "$total" && is_uint "$used" && is_uint "$avail" && (( total > 0 )); then
      if (( avail < 2097152 || used * 100 / total >= 90 )); then
        local disk_remedy="free space in the guest over ./vm.sh ssh (clear ~/Library/Caches, Downloads and old attachments)"
        [[ -f "$VMD/base.qcow2" ]] && disk_remedy+=", or run ./vm.sh reset to restore the clean base disk"
        warn_c guest-disk "low space on /System/Volumes/Data: $(fmt_bytes $(( avail * 1024 ))) free of $(fmt_bytes $(( total * 1024 )))" \
          "$disk_remedy"
      else
        pass guest-disk "$(fmt_bytes $(( avail * 1024 ))) free on /System/Volumes/Data"
      fi
    else
      warn_c guest-disk "cannot parse free space on /System/Volumes/Data" \
        "inspect the guest with ./vm.sh ssh 'df -h /System/Volumes/Data'"
    fi
  fi

  local agent_issues=() agents_need_restore=0
  case "$agent_bb" in
    ok) ;;
    missing) agent_issues+=("BlueBubbles LaunchAgent missing (~/Library/LaunchAgents/local.imessagebox.bluebubbles.plist)"); agents_need_restore=1 ;;
    malformed) agent_issues+=("BlueBubbles LaunchAgent malformed (~/Library/LaunchAgents/local.imessagebox.bluebubbles.plist)"); agents_need_restore=1 ;;
    unloaded) agent_issues+=("BlueBubbles LaunchAgent not loaded (local.imessagebox.bluebubbles)") ;;
    *) agent_issues+=("BlueBubbles LaunchAgent status unknown"); agents_need_restore=1 ;;
  esac
  case "$agent_ka" in
    ok) ;;
    missing) agent_issues+=("keepalive LaunchAgent missing (~/Library/LaunchAgents/local.imessagebox.keepalive.plist)"); agents_need_restore=1 ;;
    malformed) agent_issues+=("keepalive LaunchAgent malformed (~/Library/LaunchAgents/local.imessagebox.keepalive.plist)"); agents_need_restore=1 ;;
    unloaded) agent_issues+=("keepalive LaunchAgent not loaded (local.imessagebox.keepalive)") ;;
    *) agent_issues+=("keepalive LaunchAgent status unknown"); agents_need_restore=1 ;;
  esac
  if (( ${#agent_issues[@]} )); then
    local agent_remedy
    if (( agents_need_restore )); then
      agent_remedy="recreate the LaunchAgent plist(s) over ./vm.sh ssh (see guest/firstboot.sh) and run ./vm.sh restart"
      [[ -f "$VMD/base.qcow2" ]] && agent_remedy+=", or run ./vm.sh reset to restore the clean base disk"
    else
      agent_remedy="run ./vm.sh restart to reload the LaunchAgents (or inspect over ./vm.sh ssh)"
    fi
    warn_c guest-agents "${agent_issues[*]}" "$agent_remedy"
  else
    pass guest-agents "BlueBubbles and keepalive LaunchAgents valid and loaded"
  fi

  if [[ "$keepalive" == ok ]]; then
    pass guest-keepalive "/Library/imessage-box/keepalive.sh present"
  else
    local ka_remedy="recreate /Library/imessage-box/keepalive.sh over ./vm.sh ssh (see guest/firstboot.sh)"
    [[ -f "$VMD/base.qcow2" ]] && ka_remedy+=", or run ./vm.sh reset to restore the clean base disk"
    warn_c guest-keepalive "/Library/imessage-box/keepalive.sh missing or unreadable" "$ka_remedy"
  fi
}

check_guest_ssh() {
  if (( ! ST_OK )); then
    skip_c guest-ssh "box status unavailable"
    return 0
  fi
  if [[ "$ST_VM_RUNNING" != true ]]; then
    skip_c guest-ssh "VM not running"
    return 0
  fi
  if ! is_valid_port SSH_PORT "$SSH_PORT"; then
    skip_c guest-ssh "SSH_PORT configuration invalid"
    return 0
  fi
  if [[ "$INSTALL_STATE" == incomplete ]] && ! is_done provisioned; then
    skip_c guest-ssh "install has not reached guest SSH stage yet"
    return 0
  fi
  if ! have ssh; then
    warn_c guest-ssh "'ssh' command missing; skipping guest SSH probe" "install openssh client"
    return 0
  fi
  local key="$SECRETS/guest_ssh_ed25519"
  if [[ ! -f "$key" ]]; then
    fail_c guest-ssh "guest SSH private key missing" "re-run ./install.sh or restore state/secrets/guest_ssh_ed25519"
    return 0
  fi
  if [[ ! -r "$key" ]]; then
    fail_c guest-ssh "guest SSH private key is not readable" "fix ownership and run chmod 600 state/secrets/guest_ssh_ed25519"
    return 0
  fi
  if have stat; then
    local mode
    mode="$(stat -c %a "$key" 2>/dev/null || true)"
    if [[ -n "$mode" && "$mode" != 600 && "$mode" != 400 ]]; then
      warn_c guest-ssh "SSH key permissions are $mode (expected 600)" "chmod 600 state/secrets/guest_ssh_ed25519"
    fi
  fi
  # Use the installer's pinned host key without adding or updating any keys.
  # Keep the remote probe compatible with the guest login shell (/bin/zsh) as well as POSIX sh.
  local probe_script=""
  IFS= read -r -d '' probe_script <<'EOF' || true
printf 'GUEST_PROBE=1\n'
disk_vals="$(df -Pk /System/Volumes/Data 2>/dev/null | awk 'NR==2 && NF>=4 {print $2, $3, $4}')"
if [ -n "$disk_vals" ]; then
  printf 'GUEST_DISK=%s\n' "$disk_vals"
else
  printf 'GUEST_DISK=err\n'
fi
guest_uid="$(id -u 2>/dev/null)"
for name in bluebubbles keepalive; do
  plist="$HOME/Library/LaunchAgents/local.imessagebox.$name.plist"
  label="local.imessagebox.$name"
  if [ ! -f "$plist" ]; then
    state=missing
  elif ! plutil -lint "$plist" >/dev/null 2>&1; then
    state=malformed
  elif [ -z "$guest_uid" ] || ! launchctl print "gui/$guest_uid/$label" >/dev/null 2>&1; then
    state=unloaded
  else
    state=ok
  fi
  printf 'GUEST_AGENT=%s:%s\n' "$name" "$state"
done
if [ -f /Library/imessage-box/keepalive.sh ] && [ -r /Library/imessage-box/keepalive.sh ]; then
  printf 'GUEST_KEEPALIVE=ok\n'
else
  printf 'GUEST_KEEPALIVE=missing\n'
fi
EOF
  local ssh_cmd=(
    ssh
    -i "$key"
    -p "$SSH_PORT"
    -o IdentitiesOnly=yes
    -o UserKnownHostsFile="$guest_known_hosts"
    -o GlobalKnownHostsFile=/dev/null
    -o StrictHostKeyChecking=yes
    -o UpdateHostKeys=no
    -o ControlMaster=no
    -o ControlPath=none
    -o ConnectTimeout="$SSH_TIMEOUT"
    -o BatchMode=yes
    -o LogLevel=ERROR
    "$GUEST_USER@127.0.0.1"
    "$probe_script"
  )
  local rc=0 out=""
  if have timeout; then
    out="$(timeout "$SSH_TIMEOUT" "${ssh_cmd[@]}" </dev/null 2>/dev/null)" || rc=$?
  else
    out="$("${ssh_cmd[@]}" </dev/null 2>/dev/null)" || rc=$?
  fi
  if (( rc == 0 )); then
    pass guest-ssh "reachable on 127.0.0.1:$SSH_PORT"
    check_guest_health "$out"
  else
    fail_c guest-ssh "unreachable on 127.0.0.1:$SSH_PORT" \
      "wait ~60s after boot, or inspect the guest over VNC (./vm.sh vnc on)"
  fi
}

# ------------------------------------------------------------------ BlueBubbles API, sign-in & Private API
check_bluebubbles() {
  if [[ "$INSTALL_STATE" == uninstalled ]]; then
    skip_c api "not installed yet"
    skip_c sign-in "not installed yet"
    skip_c private-api "not installed yet"
    return 0
  fi
  if (( ! ST_OK )); then
    skip_c api "box status unavailable"
    skip_c sign-in "box status unavailable"
    skip_c private-api "box status unavailable"
    return 0
  fi
  if [[ "$ST_VM_RUNNING" != true ]]; then
    if [[ "$INSTALL_STATE" == installed && "$ST_BB_INSTALLED" != true ]]; then
      fail_c api "BlueBubbles password file missing" "re-run ./install.sh"
    else
      skip_c api "VM not running"
    fi
    skip_c sign-in "VM not running"
    skip_c private-api "VM not running"
    return 0
  fi
  if [[ "$ST_VM_RUNNING" == true && "$INSTALL_STATE" == incomplete ]] && ! is_done provisioned; then
    skip_c api "install has not reached BlueBubbles stage yet"
    skip_c sign-in "install has not reached BlueBubbles stage yet"
    skip_c private-api "install has not reached BlueBubbles stage yet"
    return 0
  fi
  if [[ "$ST_BB_INSTALLED" != true ]]; then
    fail_c api "BlueBubbles not installed (password file missing)" "re-run ./install.sh"
    skip_c sign-in "BlueBubbles not installed"
    skip_c private-api "BlueBubbles not installed"
    return 0
  fi
  if [[ "$ST_BB_REACHABLE" != true ]]; then
    fail_c api "BlueBubbles API not responding on $(local_addr):$BB_PORT" \
      "wait ~60s after boot (keepalive auto-restarts it), check guest via ./vm.sh ssh, or ./vm.sh restart"
    skip_c sign-in "BlueBubbles API unreachable"
    skip_c private-api "BlueBubbles API unreachable"
    return 0
  fi
  if [[ -z "$ST_BB_SIGNED_IN" && "$ST_EXIT_CODE" == 1 ]]; then
    fail_c api "BlueBubbles answered ping but server/info was invalid" \
      "restart BlueBubbles in the guest or run ./vm.sh restart"
    skip_c sign-in "BlueBubbles server/info unavailable"
    skip_c private-api "BlueBubbles server/info unavailable"
    return 0
  fi

  local ver_desc="up"
  [[ -n "$ST_BB_VERSION" ]] && ver_desc="server $ST_BB_VERSION"
  [[ -n "$ST_BB_OS_VERSION" ]] && ver_desc+=" on macOS $ST_BB_OS_VERSION"
  pass api "BlueBubbles reachable ($ver_desc)"

  if [[ "$ST_BB_SIGNED_IN" == true ]]; then
    pass sign-in "iMessage signed in"
  elif [[ "$ST_BB_SIGNED_IN" == false ]]; then
    warn_c sign-in "iMessage is not signed in" "run ./signin.sh (or enable VNC with ./vm.sh vnc on)"
  else
    warn_c sign-in "iMessage sign-in status unknown" "check ./status.sh or run ./signin.sh"
  fi

  if [[ "$ST_BB_PRIVATE_API" == true ]]; then
    if [[ "$ST_BB_HELPER_CONNECTED" == true ]]; then
      pass private-api "enabled and helper connected"
    else
      warn_c private-api "enabled, but helper is disconnected" \
        "run ./vm.sh private-api on (or restart Messages/VM)"
    fi
  elif [[ "$ST_BB_PRIVATE_API" == false ]]; then
    if [[ "$PRIVATE_API" == 1 && "$SIP" == on ]]; then
      warn_c private-api "disabled in BlueBubbles (config has PRIVATE_API=1, but SIP=on prevents it)" \
        "set PRIVATE_API=0 in box.conf, or rebuild with SIP=off and run ./vm.sh private-api on"
    elif [[ "$PRIVATE_API" == 1 ]]; then
      warn_c private-api "disabled in BlueBubbles (config has PRIVATE_API=1)" \
        "run ./vm.sh private-api on"
    else
      pass private-api "disabled (matches config)"
    fi
  else
    warn_c private-api "Private API status unknown" "run ./vm.sh private-api status"
  fi
}

# ------------------------------------------------------------------ main
collect_status
detect_lifecycle

check_config
if [[ "$INSTALL_STATE" == uninstalled && -x "$INSTALL_SH" ]]; then
  check_host_via_installer
else
  check_host_runtime
fi
check_disk
check_install_stage
check_network
check_ports
check_vm_and_service
check_guest_ssh
check_bluebubbles

printf '\nSummary: %d passed, %d warnings, %d failed\n' "$PASSES" "$WARNS" "$FAILS"
if (( FAILS > 0 )); then
  exit 1
elif (( WARNS > 0 )); then
  exit 2
fi
exit 0
