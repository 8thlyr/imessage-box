#!/usr/bin/env bash
# imessage-box installer: Linux + KVM host -> macOS VM running BlueBubbles, ready for ./signin.sh.
# Idempotent and resumable: re-run it after any failure and it continues where it stopped.
#
#   ./install.sh                    full install (about 40-45 min, no clicks)
#   ./install.sh --lean             use the 3 GiB RAM lean profile (good for 6-8 GB leftover boxes)
#   ./install.sh --bind SPEC        bind BlueBubbles to tailscale, lan, loopback, or an explicit IP
#   ./install.sh --no-private-api   leave BlueBubbles Private API off (default: on when SIP=off)
#   ./install.sh --check            host checks only, changes nothing
#   ./install.sh --dry-run          print what would run, change nothing
#   ./install.sh --smoke-test       install host packages, tune KVM, download macOS Recovery/OpenCore
#                                   and generate secrets, then boot Recovery on a temporary disk to
#                                   prove the Terminal automation; refuses to erase existing VM disks
#   ./install.sh --no-service       do not install the systemd unit; start the VM directly
#
# Optional settings: copy box.conf.example to box.conf. Log: state/logs/install-*.log
set -euo pipefail
. "$(dirname "$0")/lib/common.sh"

MODE=install SERVICE=1 LEAN_FLAG=0 BIND_SPEC="" PAPI_FLAG=""
while (( $# )); do
  case "$1" in
    --check) MODE=check ;;
    --dry-run) DRY_RUN=1 ;;
    --smoke-test) MODE=smoke ;;
    --no-service) SERVICE=0 ;;
    --lean) LEAN_FLAG=1 ;;
    --bind)
      (( $# >= 2 )) && [[ -n "$2" ]] || die "--bind requires a value (tailscale, lan, loopback, or an IP)"
      BIND_SPEC="$2"; shift ;;
    --bind=*)
      BIND_SPEC="${1#--bind=}"
      [[ -n "$BIND_SPEC" ]] || die "--bind requires a value (tailscale, lan, loopback, or an IP)" ;;
    --private-api) PAPI_FLAG=1 ;;
    --no-private-api) PAPI_FLAG=0 ;;
    -h|--help) sed -n '2,${/^#/!q;p;}' "$0"; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

refuse_root "./install.sh"

smoke_guard() {
  if [[ -e "$VMD/disk.qcow2" || -L "$VMD/disk.qcow2" || -e "$VMD/base.qcow2" || -L "$VMD/base.qcow2" ]]; then
    die "--smoke-test refuses to erase an existing VM disk in $VMD (disk.qcow2 or base.qcow2); move it aside first"
  fi
  if is_done macos-installed; then
    die "macOS is already installed here; the smoke test would wipe it"
  fi
}

if [[ "$MODE" == smoke ]]; then
  smoke_guard
fi

CONF_UPDATES=()
if [[ "$LEAN_FLAG" == 1 ]]; then
  RAM_MB=3072
  MEM_HIGH_MB=3584
  MEM_MAX_MB=4096
  MEM_SWAP_MAX_MB=1024
  CPU_QUOTA=150%
  IO_WEIGHT=50
  OOM_SCORE_ADJUST=200
  CONF_UPDATES+=(
    "RAM_MB=$RAM_MB" "MEM_HIGH_MB=$MEM_HIGH_MB" "MEM_MAX_MB=$MEM_MAX_MB"
    "MEM_SWAP_MAX_MB=$MEM_SWAP_MAX_MB" "CPU_QUOTA=$CPU_QUOTA"
    "IO_WEIGHT=$IO_WEIGHT" "OOM_SCORE_ADJUST=$OOM_SCORE_ADJUST"
  )
fi
BIND_DEFERRED=0
if [[ -n "$BIND_SPEC" ]]; then
  if [[ "$MODE" != check && "$DRY_RUN" != 1 ]]; then
    case "$BIND_SPEC" in
      lan) have ip || have python3 || BIND_DEFERRED=1 ;;
      tailscale|ts) have tailscale || have ip || BIND_DEFERRED=1 ;;
    esac
  fi
  if (( ! BIND_DEFERRED )); then
    BIND_ADDR="$(resolve_bind_addr "$BIND_SPEC")"
    CONF_UPDATES+=("BIND_ADDR=$BIND_ADDR")
  fi
fi
if [[ -n "$PAPI_FLAG" ]]; then
  PRIVATE_API="$PAPI_FLAG"
  CONF_UPDATES+=("PRIVATE_API=$PRIVATE_API")
fi

CONF_SAVED=0
CONF_EXISTED=0
CONF_BACKUP=""

save_conf_updates() {
  (( ${#CONF_UPDATES[@]} )) || return 0
  local tmp kv key line
  local -A updates=()
  mkdir -p "$(dirname "$BOX_CONF")"
  if [[ -f "$BOX_CONF" ]]; then
    CONF_EXISTED=1
    CONF_BACKUP="$(mktemp)"
    cp -p "$BOX_CONF" "$CONF_BACKUP"
  else
    CONF_EXISTED=0
  fi
  tmp="$(mktemp "${BOX_CONF}.XXXXXX")"
  for kv in "${CONF_UPDATES[@]}"; do updates["${kv%%=*}"]="${kv#*=}"; done
  # Preserve unrelated lines (including a final unterminated one). Write
  # updated values as shell literals, once, after removing old assignments.
  {
    if [[ -f "$BOX_CONF" ]]; then
      while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([a-zA-Z_][a-zA-Z_0-9]*)= ]]; then
          key="${BASH_REMATCH[2]}"
          [[ ! -v "updates[$key]" ]] || continue
        fi
        printf '%s\n' "$line"
      done < "$BOX_CONF"
    fi
    for kv in "${CONF_UPDATES[@]}"; do printf '%s=%q\n' "${kv%%=*}" "${kv#*=}"; done
  } > "$tmp"
  if (( CONF_EXISTED )); then
    chmod --reference="$CONF_BACKUP" "$tmp" 2>/dev/null || true
  fi
  mv -f "$tmp" "$BOX_CONF"
  CONF_SAVED=1
  log "saved CLI options to $BOX_CONF (${CONF_UPDATES[*]})"
}

restore_conf_updates() {
  (( CONF_SAVED )) || return 0
  local tmp
  if (( CONF_EXISTED )); then
    if [[ -n "$CONF_BACKUP" && -f "$CONF_BACKUP" ]]; then
      tmp="$(mktemp "${BOX_CONF}.XXXXXX")"
      if cp -p "$CONF_BACKUP" "$tmp" 2>/dev/null && mv -f "$tmp" "$BOX_CONF" 2>/dev/null; then
        warn "restored previous $BOX_CONF"
      else
        rm -f "$tmp" 2>/dev/null || true
        warn "failed to restore $BOX_CONF during rollback"
      fi
      rm -f "$CONF_BACKUP" 2>/dev/null || true
    fi
  else
    if rm -f "$BOX_CONF" 2>/dev/null; then
      warn "removed newly written $BOX_CONF"
    else
      warn "failed to remove $BOX_CONF during rollback"
    fi
  fi
  CONF_SAVED=0
  CONF_BACKUP=""
}

if [[ "$MODE" != check && "$DRY_RUN" != 1 ]]; then
  ensure_state_dirs
  if have flock; then
    exec 9>"$STATE_DIR/install.lock"
    flock -n 9 || die "another ./install.sh is already running (lock: $STATE_DIR/install.lock)"
  fi
  LOG="$LOGS/install-$(date +%Y%m%d-%H%M%S).log"
  exec > >(tee -a "$LOG") 2>&1
  log "imessage-box install ($MODE) log: $LOG"
else
  log "imessage-box install ($MODE$([[ "$DRY_RUN" == 1 ]] && echo ', dry run'))"
fi

SUDO=sudo
[[ $EUID -eq 0 ]] && SUDO=""
GB=$((1024 * 1024 * 1024))
DISK_BYTES=0

# ------------------------------------------------------------------ host checks
detect_pm() {
  if have pacman; then echo pacman; elif have apt-get; then echo apt; elif have dnf; then echo dnf
  elif have zypper; then echo zypper; else echo unknown; fi
}

# pkg_for PM COMMAND: the package that provides COMMAND.
pkg_for() {
  case "$1:$2" in
    pacman:qemu-system-x86_64) echo qemu-base ;;  apt:qemu-system-x86_64) echo qemu-system-x86 ;;
    dnf:qemu-system-x86_64) echo qemu-system-x86-core ;;  zypper:qemu-system-x86_64) echo qemu-x86 ;;
    apt:qemu-img) echo qemu-utils ;;  zypper:qemu-img) echo qemu-tools ;;  *:qemu-img) echo qemu-img ;;
    *:mcopy) echo mtools ;;
    pacman:python3) echo python ;;  *:python3) echo python3 ;;
    pacman:ssh*|zypper:ssh*) echo openssh ;;  apt:ssh*) echo openssh-client ;;  dnf:ssh*) echo openssh-clients ;;
    dnf:ss|dnf:ip) echo iproute ;;  *:ss|*:ip) echo iproute2 ;;
    *) echo "$2" ;;
  esac
}

preflight() {
  step "Checking the host"
  local fail=0 virt virt_container="" virt_hint="" cpu flags avail_mb free_gb pm check_dir
  local sysroot=""
  if [[ "$MODE" == check ]]; then sysroot="${IMESSAGE_BOX_SYSROOT:-}"; fi
  local missing=() pkgs=() c p devs need_sudo=0 kvm_missing=0 kvm_no_rw=0 kvm_mod=kvm_intel
  [[ "$(uname -s)" == Linux && "$(uname -m)" == x86_64 ]] || die "needs Linux on x86_64 (found $(uname -s) $(uname -m))"
  if [[ -f "$BOX_CONF" ]]; then
    log "config: $BOX_CONF (BIND_ADDR=$BIND_ADDR, RAM_MB=$RAM_MB, CPUS=$CPUS, VNC_MODE=$VNC_MODE, PRIVATE_API=$PRIVATE_API)"
  else
    log "config: defaults (BIND_ADDR=$BIND_ADDR, RAM_MB=$RAM_MB, CPUS=$CPUS, VNC_MODE=$VNC_MODE, PRIVATE_API=$PRIVATE_API; copy box.conf.example to box.conf to customize)"
  fi
  if [[ "$BIND_SPEC" == lan ]] && (( ! BIND_DEFERRED )); then
    warn "BIND_ADDR=$BIND_ADDR (LAN): keep port $BB_PORT firewalled from the public internet"
  fi
  flags="$(grep -m1 '^flags' "${sysroot}/proc/cpuinfo" 2>/dev/null || true)"
  cpu="$(awk -F: '/^model name/{sub(/^[[:space:]]+/, "", $2); print $2; exit}' "${sysroot}/proc/cpuinfo" 2>/dev/null || true)"
  [[ -n "$cpu" ]] || cpu="unknown"
  virt="$(systemd-detect-virt 2>/dev/null || true)"
  [[ "$virt" == none ]] && virt=""
  virt_container="$(systemd-detect-virt --container 2>/dev/null || true)"
  [[ "$virt_container" == none ]] && virt_container=""
  if [[ -z "$virt_container" ]]; then
    case "$virt" in
      lxc|lxc-libvirt|openvz|docker|podman|systemd-nspawn) virt_container="$virt" ;;
    esac
  fi
  pm="$(detect_pm)"
  local distro="?"
  if [[ -r "${sysroot}/etc/os-release" ]]; then
    # shellcheck source=/dev/null
    distro="$(. "${sysroot}/etc/os-release"; echo "${PRETTY_NAME:-?}")"
  elif [[ -r /etc/os-release ]]; then
    # shellcheck source=/dev/null
    distro="$(. /etc/os-release; echo "${PRETTY_NAME:-?}")"
  fi
  log "CPU: $cpu; distro: $distro; package manager: $pm"
  if [[ -n "$virt_container" ]]; then
    if [[ "$virt_container" == lxc || "$virt_container" == lxc-libvirt ]]; then
      die "this machine is an LXC container ($virt_container), not a full VM. imessage-box needs a Linux QEMU/KVM VM (for example a Debian VM on Proxmox VE with 'cpu: host' and nested KVM enabled; see ./proxmox.sh guide and docs/proxmox.md)."
    fi
    warn "container detected ($virt_container); a full Linux VM with nested KVM is recommended"
  fi
  if [[ -d "${sysroot}/etc/pve" ]] && have qm; then
    log "Proxmox VE host detected: to prepare a Linux guest VM for nested virtualization, use ./proxmox.sh (see docs/proxmox.md)"
  fi
  if ! grep -qwE 'vmx|svm' <<<"$flags"; then
    if [[ -n "$virt" ]]; then
      if [[ "$virt" == kvm || "$virt" == qemu ]]; then
        die "this machine is itself a VM ($virt) without nested virtualization. Enable nested KVM on the hypervisor host and expose CPU passthrough (on Proxmox VE: run './proxmox.sh check' and './proxmox.sh apply <vmid>' on the host while this VM is stopped, then cold-start it; see docs/proxmox.md), or use a cloud VM with nested virtualization / bare metal."
      fi
      die "this machine is itself a VM ($virt) without nested virtualization. Turn on nested virtualization for it in your hypervisor or cloud (for example a GCP instance with --enable-nested-virtualization, an Azure Dv3/Ev3+ size, Proxmox 'cpu: host', or a bare-metal instance), then re-run."
    fi
    die "the CPU does not expose Intel VT-x or AMD-V; enable virtualization in the BIOS/UEFI"
  fi
  if ! grep -qw avx2 <<<"$flags"; then
    if [[ -n "$virt" ]]; then
      die "Ventura needs AVX2. If the host supports it, switch the VM CPU type to 'host' and cold-start the VM. On Proxmox VE see './proxmox.sh plan <vmid>'."
    fi
    die "the CPU lacks AVX2, which macOS Ventura needs"
  fi
  if [[ "$virt" == kvm || "$virt" == qemu ]]; then
    virt_hint="host is a $virt VM; verify nested KVM on the hypervisor and VM 'cpu: host', e.g. './proxmox.sh check' on Proxmox"
  elif [[ -n "$virt" ]]; then
    virt_hint="host is a $virt VM, so nested virtualization may be off"
  fi
  if [[ ! -e "${sysroot}/dev/kvm" ]]; then
    grep -qw vmx <<<"$flags" || kvm_mod=kvm_amd
    if [[ "$MODE" == check ]]; then
      warn "/dev/kvm is missing; load it with 'sudo modprobe $kvm_mod'${virt_hint:+ ($virt_hint)}"; fail=1
    else
      kvm_missing=1; need_sudo=1
    fi
  fi
  if [[ -e "${sysroot}/dev/kvm" && ! ( -r "${sysroot}/dev/kvm" && -w "${sysroot}/dev/kvm" ) ]]; then
    need_sudo=1
    if [[ "$MODE" == check ]]; then
      warn "no read/write access to /dev/kvm; fix with 'sudo usermod -aG kvm $(id -un)' (then re-login) or 'sudo setfacl -m u:$(id -un):rw /dev/kvm'"; fail=1
    else
      kvm_no_rw=1
    fi
  fi
  for c in qemu-system-x86_64 qemu-img mcopy python3 curl git ssh ssh-keygen ss ip; do
    have "$c" && continue
    missing+=("$c")
    p="$(pkg_for "$pm" "$c")"
    [[ " ${pkgs[*]} " == *" $p "* ]] || pkgs+=("$p")
  done
  if (( ${#missing[@]} )); then
    need_sudo=1
    if [[ "$pm" == unknown ]]; then
      warn "missing host tools (${missing[*]}) and package manager is unknown; install qemu (system-x86_64 + qemu-img), mtools, python3, curl, git, openssh client, and iproute2"; fail=1
    else
      log "missing host tools (${missing[*]}): ./install.sh will install ${pkgs[*]} via $pm"
    fi
  fi
  if have qemu-system-x86_64; then
    if ! devs="$(qemu-system-x86_64 -device help 2>/dev/null)"; then
      warn "qemu-system-x86_64 failed to run ('qemu-system-x86_64 -device help')"; fail=1
    else
      if ! grep -q '"isa-applesmc"' <<<"$devs"; then
        warn "installed qemu has no isa-applesmc device (RHEL/CentOS qemu-kvm strips it; use upstream or Fedora/Debian/Arch qemu)"; fail=1
      fi
      if ! grep -q '"vmware-svga"' <<<"$devs"; then
        warn "installed qemu has no vmware-svga device"; fail=1
      fi
      if [[ "$DISK_BUS" == nvme ]] && ! grep -q '"nvme"' <<<"$devs"; then
        warn "installed qemu has no nvme device (set DISK_BUS=sata in box.conf)"; fail=1
      fi
    fi
  fi
  local meminfo="/proc/meminfo"
  [[ -r "${sysroot}/proc/meminfo" ]] && meminfo="${sysroot}/proc/meminfo"
  avail_mb="$(awk '/MemAvailable/{print int($2/1024)}' "$meminfo" 2>/dev/null || true)"
  if [[ -n "$avail_mb" ]] && (( avail_mb < RAM_MB + 512 )); then
    warn "only ${avail_mb} MB RAM available; the VM wants $RAM_MB MB (+ ~512 MB qemu overhead). Free RAM or set RAM_MB=3072 in box.conf (works with TRIM_GUEST=1)"; fail=1
  fi
  check_dir="$STATE_DIR"
  while [[ ! -d "$check_dir" && "$check_dir" != / ]]; do check_dir="$(dirname "$check_dir")"; done
  free_gb=$(( $(df -P -k "$check_dir" | awk 'NR==2{print $4}') / 1024 / 1024 ))
  # Measured on Ventura: NVMe (with native TRIM) peaks ~32 GB / ~11 GB final (~15 GB uncompressed);
  # SATA (no TRIM) peaks ~45 GB / ~21 GB final (~27 GB uncompressed).
  local used_gb=0 peak_gb=32 final_gb="~11 GB" need_gb
  if [[ "$DISK_BUS" == nvme ]]; then
    if [[ "$SNAPSHOT" != 1 || "$COMPRESS_BASE" != 1 ]]; then peak_gb=30; final_gb="~15 GB"; fi
  else
    peak_gb=45; final_gb="~21 GB"
    if [[ "$SNAPSHOT" != 1 || "$COMPRESS_BASE" != 1 ]]; then peak_gb=40; final_gb="~27 GB"; fi
  fi
  [[ -f "$VMD/disk.qcow2" ]] && used_gb=$(( used_gb + $(du -k "$VMD/disk.qcow2" | cut -f1) / 1024 / 1024 ))
  [[ -f "$VMD/base.qcow2" ]] && used_gb=$(( used_gb + $(du -k "$VMD/base.qcow2" | cut -f1) / 1024 / 1024 ))
  need_gb=$(( peak_gb - used_gb )); (( need_gb < 5 )) && need_gb=5
  if ! is_done macos-installed && (( free_gb < need_gb )); then
    warn "${free_gb} GB free under $check_dir; the install peaks at ~${peak_gb} GB (needs about ${need_gb} GB more; ${final_gb} stays in use afterwards). Free disk space or set STATE_DIR in box.conf"; fail=1
  fi
  if have ip && ! bind_addr_assigned "$BIND_ADDR"; then
    warn "BIND_ADDR $BIND_ADDR is not on any local interface (check 'ip -br addr' or update BIND_ADDR in box.conf)"; fail=1
  fi
  if have ss; then
    local entry var addr port ignore_addr check_ports=1
    local cur_bb_addr="" cur_bb_port="" cur_ssh_port="" cur_vnc_addr="" cur_vnc_port=""
    if vm_running; then
      if ! read -r cur_bb_addr cur_bb_port cur_ssh_port cur_vnc_addr cur_vnc_port < <(vm_runtime_ports); then
        check_ports=0
      fi
    fi
    if (( check_ports )); then
      local port_checks=("BB_PORT:$BIND_ADDR:$BB_PORT" "SSH_PORT:127.0.0.1:$SSH_PORT")
      if ! is_done firstboot || [[ "$VNC_MODE" == always ]]; then
        port_checks+=("VNC_PORT:$BIND_ADDR:$VNC_PORT")
      fi
      if ! is_done firstboot; then
        port_checks+=("PROV_PORT:127.0.0.1:$PROV_PORT")
      fi
      for entry in "${port_checks[@]}"; do
        var="${entry%%:*}"
        p="${entry#*:}"
        addr="${p%:*}"
        port="${p##*:}"
        [[ "$port" =~ ^[0-9]+$ ]] || continue
        ignore_addr=""
        case "$var" in
          BB_PORT)  if [[ "$port" == "$cur_bb_port" && "$cur_bb_addr" != "-" ]]; then ignore_addr="$cur_bb_addr"; fi ;;
          SSH_PORT) if [[ "$port" == "$cur_ssh_port" ]]; then ignore_addr="127.0.0.1"; fi ;;
          VNC_PORT) if [[ "$port" == "$cur_vnc_port" && "$cur_vnc_addr" != "-" ]]; then ignore_addr="$cur_vnc_addr"; fi ;;
        esac
        if ! port_free "$addr" "$port" "$ignore_addr"; then
          warn "port $addr:$port is already in use (check 'ss -ltnp \"sport = :$port\"' or set $var in box.conf)"; fail=1
        fi
      done
    fi
  fi
  if [[ "$EUID" -ne 0 ]]; then
    local ig rep
    ig="$(cat /sys/module/kvm/parameters/ignore_msrs 2>/dev/null || true)"
    rep="$(cat /sys/module/kvm/parameters/report_ignored_msrs 2>/dev/null || true)"
    if [[ "$ig" != Y || "$rep" == Y || ( "$SERVICE" == 1 && -d /run/systemd/system ) ]]; then need_sudo=1; fi
    if (( need_sudo )); then
      if grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/self/status 2>/dev/null; then
        warn "this shell has NoNewPrivs set, so sudo cannot run (run from a normal shell, or pass --no-service if host setup is already done)"
        [[ "$MODE" == check ]] && fail=1
      elif ! have sudo; then
        warn "sudo is not installed; install sudo or pass --no-service if packages and kvm are already set up"; fail=1
      fi
    fi
  fi
  if [[ ! "$PROV_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || (( PROV_PORT > 65535 )); then
    warn "PROV_PORT must be 1-65535 (got $PROV_PORT)"; fail=1
  fi
  if [[ ! "$DISK_GB" =~ ^[1-9][0-9]*$ ]]; then
    warn "DISK_GB must be a positive integer in GiB (got $DISK_GB)"; fail=1
  fi
  [[ "$SIP" == off || "$SIP" == on ]] || { warn "SIP must be off or on (got $SIP)"; fail=1; }
  [[ "$PRIVATE_API" == 0 || "$PRIVATE_API" == 1 ]] || { warn "PRIVATE_API must be 0 or 1 (got $PRIVATE_API)"; fail=1; }
  if ! validate_unit_config; then
    fail=1
  fi
  if [[ "$PRIVATE_API" == 1 && "$SIP" == on ]]; then
    warn "PRIVATE_API=1 requires SIP=off; BlueBubbles Private API will stay disabled while SIP=on"
  fi
  [[ "$MACOS" == ventura ]] || warn "MACOS=$MACOS is untested; Ventura is the tested version"
  if (( fail )); then
    [[ "$MODE" == check ]] && die "host checks found problems (above)"
    [[ "${FORCE:-0}" == 1 ]] || die "fix the problems above, or re-run with FORCE=1 to ignore them"
  fi
  if (( kvm_missing )); then
    run $SUDO modprobe "$kvm_mod" || true
    [[ -e "${sysroot}/dev/kvm" || "$DRY_RUN" == 1 ]] || die "/dev/kvm is missing (kvm module not loaded${virt_hint:+; $virt_hint})"
    if [[ -e "${sysroot}/dev/kvm" && ! ( -r "${sysroot}/dev/kvm" && -w "${sysroot}/dev/kvm" ) ]]; then kvm_no_rw=1; fi
  fi
  if (( kvm_no_rw )); then
    run $SUDO usermod -aG kvm "$(id -un)"
    if have setfacl; then run $SUDO setfacl -m "u:$(id -un):rw" /dev/kvm; fi
    [[ -w /dev/kvm || "$DRY_RUN" == 1 ]] || die "added you to the kvm group; log out and back in, then re-run"
  fi
  ok "host looks fine: KVM, AVX2, ${avail_mb} MB RAM free, ${free_gb} GB disk free (peak ~${peak_gb} GB, ${final_gb} final)"
}

# ------------------------------------------------------------------ packages

deps() {
  step "Installing host packages"
  local pkgs=() c pm p
  pm="$(detect_pm)"
  for c in qemu-system-x86_64 qemu-img mcopy python3 curl git ssh ssh-keygen ss ip; do
    have "$c" && continue
    p="$(pkg_for "$pm" "$c")"
    [[ " ${pkgs[*]} " == *" $p "* ]] || pkgs+=("$p")
  done
  if (( ${#pkgs[@]} )); then
    # Only what is missing: no upgrades of installed packages (no partial upgrades on Arch).
    log "installing: ${pkgs[*]}"
    case "$pm" in
      pacman) run $SUDO pacman -S --needed --noconfirm "${pkgs[@]}" ;;
      apt) run $SUDO apt-get update; run $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y "${pkgs[@]}" ;;
      dnf) run $SUDO dnf install -y "${pkgs[@]}" ;;
      zypper) run $SUDO zypper --non-interactive install "${pkgs[@]}" ;;
      *) die "unknown distro; install these yourself: qemu (system-x86_64 + qemu-img), mtools, python3, curl, git, openssh client, iproute2" ;;
    esac
  fi
  [[ "$DRY_RUN" == 1 ]] && return 0
  for c in qemu-system-x86_64 qemu-img mcopy python3 curl git ssh ss ip; do have "$c" || die "$c is still missing after installing packages"; done
  local devs
  devs="$(qemu-system-x86_64 -device help 2>/dev/null)"
  grep -q '"isa-applesmc"' <<<"$devs" || die "this qemu build has no isa-applesmc device (RHEL/CentOS qemu-kvm strips it; use upstream or Fedora/Debian/Arch qemu)"
  grep -q '"vmware-svga"' <<<"$devs" || die "this qemu build has no vmware-svga device"
  ok "packages: $(qemu-system-x86_64 --version | head -1)"
}

kvm_tuning() {
  # macOS touches MSRs KVM does not emulate; without ignore_msrs the guest crashes at boot.
  local ig rep
  ig="$(cat /sys/module/kvm/parameters/ignore_msrs 2>/dev/null || true)"
  rep="$(cat /sys/module/kvm/parameters/report_ignored_msrs 2>/dev/null || true)"
  if [[ "$ig" == Y && "$rep" != Y ]]; then return 0; fi
  step "Setting kvm ignore_msrs=1 report_ignored_msrs=0"
  if ! grep -qs 'ignore_msrs=1' /etc/modprobe.d/*.conf; then
    (umask 022; run $SUDO tee /etc/modprobe.d/imessage-box-kvm.conf >/dev/null <<<"options kvm ignore_msrs=1 report_ignored_msrs=0")
    run $SUDO chmod 644 /etc/modprobe.d/imessage-box-kvm.conf
  fi
  if [[ "$DRY_RUN" == 1 ]]; then
    run "echo 1 > /sys/module/kvm/parameters/ignore_msrs"
    run "echo 0 > /sys/module/kvm/parameters/report_ignored_msrs"
  else
    echo 1 | $SUDO tee /sys/module/kvm/parameters/ignore_msrs >/dev/null
    [[ -w /sys/module/kvm/parameters/report_ignored_msrs ]] || true
    if [[ -e /sys/module/kvm/parameters/report_ignored_msrs ]]; then
      echo 0 | $SUDO tee /sys/module/kvm/parameters/report_ignored_msrs >/dev/null
    fi
  fi
}

# ------------------------------------------------------------------ downloads (cached)
fetch() { # URL OUT SHA256
  local url="$1" out="$2" sha="$3" rc=0 http_code=""
  if [[ -f "$out" ]] && printf '%s  %s\n' "$sha" "$out" | sha256sum -c --quiet - 2>/dev/null; then return 0; fi
  if [[ -f "$out.part" ]] && printf '%s  %s\n' "$sha" "$out.part" | sha256sum -c --quiet - 2>/dev/null; then
    run mv -f "$out.part" "$out"
    return 0
  fi
  log "downloading $url"
  local curl_args=(-fL --retry 3 -o "$out.part")
  if [[ -s "$out.part" ]]; then
    http_code="$(run curl "${curl_args[@]}" -C - -w '%{http_code}' "$url")" || rc=$?
    # Some mirrors ignore Range (curl 33) or reject the offset (HTTP 416).
    if (( rc == 33 )) || [[ "$http_code" == 416 ]]; then
      warn "resume rejected for $url; restarting full download"
      run curl "${curl_args[@]}" "$url"
    elif (( rc != 0 )); then
      return "$rc"
    fi
  else
    run curl "${curl_args[@]}" "$url"
  fi
  [[ "$DRY_RUN" == 1 ]] && return 0
  printf '%s  %s\n' "$sha" "$out.part" | sha256sum -c --quiet - || { rm -f "$out.part"; die "checksum mismatch for $url"; }
  mv -f "$out.part" "$out"
}

downloads() {
  step "Downloading (cached in $CACHE_DIR)"
  local pids=() p fail=0
  # Apple recovery needs OSX-KVM's fetch script, but not the other two archives.
  if [[ ! -f "$OSXKVM/OpenCore/OpenCore.qcow2" || ! -f "$INSTALLER_IMG" ]]; then
    (
      if [[ ! -f "$OSXKVM/OpenCore/OpenCore.qcow2" ]]; then
        log "OSX-KVM @ ${OSXKVM_COMMIT:0:12}"
        run rm -rf "$OSXKVM.tmp"
        run git init -q "$OSXKVM.tmp"
        run git -C "$OSXKVM.tmp" fetch -q --depth 1 "$OSXKVM_REPO" "$OSXKVM_COMMIT"
        run git -C "$OSXKVM.tmp" checkout -q FETCH_HEAD
        run mv "$OSXKVM.tmp" "$OSXKVM"
      fi
      if [[ ! -f "$INSTALLER_IMG" ]]; then
        run mkdir -p "$MACOS_DIR"
        if [[ ! -f "$MACOS_DIR/BaseSystem.dmg.ok" || ! -s "$MACOS_DIR/BaseSystem.dmg" ]]; then
          run rm -f "$MACOS_DIR/BaseSystem.dmg.ok"
          log "macOS $MACOS recovery image from Apple (~700 MB, verified against Apple's chunklist)"
          run rm -f "$MACOS_DIR/BaseSystem.dmg" "$MACOS_DIR/BaseSystem.chunklist"
          if [[ "$DRY_RUN" == 1 ]]; then
            run boxctl fetch-macos "$OSXKVM/fetch-macOS-v2.py" "$MACOS" "$MACOS_DIR"
          else
            boxctl fetch-macos "$OSXKVM/fetch-macOS-v2.py" "$MACOS" "$MACOS_DIR" > "$LOGS/fetch-macos.log" 2>&1 \
              || die "macOS download failed; see $LOGS/fetch-macos.log"
            grep -q 'Image verification complete' "$LOGS/fetch-macos.log" \
              || die "macOS recovery image failed verification; see $LOGS/fetch-macos.log"
          fi
          run touch "$MACOS_DIR/BaseSystem.dmg.ok"
        fi
        convert_installer
      fi
    ) &
    pids+=($!)
  fi
  (
    fetch "https://github.com/acidanthera/OpenCorePkg/releases/download/$OPENCORE_VERSION/OpenCore-$OPENCORE_VERSION-RELEASE.zip" \
      "$CACHE_DIR/OpenCore-$OPENCORE_VERSION-RELEASE.zip" "$OPENCORE_SHA256"
    if [[ ! -x "$CACHE_DIR/macserial" && "$DRY_RUN" != 1 ]]; then
      python3 - "$CACHE_DIR/OpenCore-$OPENCORE_VERSION-RELEASE.zip" "$CACHE_DIR/macserial" <<'EOF'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z, open(sys.argv[2], "wb") as f:
    f.write(z.read("Utilities/macserial/macserial.linux"))
EOF
      chmod 755 "$CACHE_DIR/macserial"
    fi
  ) &
  pids+=($!)
  (
    fetch "https://github.com/BlueBubblesApp/bluebubbles-server/releases/download/v$BB_VERSION/BlueBubbles-$BB_VERSION-mac.zip" \
      "$BB_ZIP" "$BB_SHA256"
  ) &
  pids+=($!)
  for p in "${pids[@]}"; do wait "$p" || fail=1; done
  (( fail == 0 )) || die "one or more downloads failed"
  ok "downloads ready"
}

convert_installer() {
  local dmg="$MACOS_DIR/BaseSystem.dmg" out="$INSTALLER_IMG"
  log "converting BaseSystem.dmg to a raw disk image"
  [[ "$DRY_RUN" == 1 ]] && { run qemu-img convert -m 16 -f dmg -O raw "$dmg" "$out"; return 0; }
  if qemu-img convert -m 16 -f dmg -O raw "$dmg" "$out.part" 2>"$LOGS/convert.log"; then mv "$out.part" "$out"; return 0; fi
  rm -f "$out.part"
  log "qemu-img cannot read this dmg ($(tail -1 "$LOGS/convert.log")); using dmg2img"
  if ! have dmg2img && [[ ! -x "$CACHE_DIR/dmg2img/dmg2img" ]]; then
    case "$(detect_pm)" in
      apt) $SUDO apt-get install -y dmg2img ;;
      dnf) $SUDO dnf install -y dmg2img ;;
      zypper) $SUDO zypper --non-interactive install dmg2img ;;
      *) # build from source
        if ! have gcc || ! have make; then die "dmg2img is not available; install dmg2img from your distro, or install gcc and make to build it"; fi
        rm -rf "$CACHE_DIR/dmg2img"
        git clone -q --depth 1 https://github.com/Lekensteyn/dmg2img.git "$CACHE_DIR/dmg2img"
        make -C "$CACHE_DIR/dmg2img" dmg2img >"$LOGS/dmg2img-build.log" 2>&1 || die "dmg2img build failed; see $LOGS/dmg2img-build.log" ;;
    esac
  fi
  local d2i; d2i="$(command -v dmg2img || echo "$CACHE_DIR/dmg2img/dmg2img")"
  "$d2i" -i "$dmg" "$out.part" >"$LOGS/convert.log" 2>&1 || die "dmg2img failed; see $LOGS/convert.log"
  mv "$out.part" "$out"
}

# ------------------------------------------------------------------ identity + secrets
secrets_gen() {
  step "Generating this box's identity and passwords"
  [[ "$DRY_RUN" == 1 ]] && { log "[dry-run] would write passwords, ssh key and SMBIOS into $SECRETS"; return 0; }
  umask 077
  [[ -s "$SECRETS/vnc-password" ]] || boxctl randpw 8 > "$SECRETS/vnc-password"   # VNC auth max is 8
  [[ -s "$SECRETS/mac-user-password" ]] || boxctl randpw 20 > "$SECRETS/mac-user-password"
  [[ -s "$SECRETS/bluebubbles-password" ]] || boxctl randpw 32 > "$SECRETS/bluebubbles-password"
  [[ -s "$SECRETS/prov-token" ]] || boxctl randpw 16 > "$SECRETS/prov-token"
  [[ -s "$SECRETS/guest-guid" ]] || python3 -c 'import uuid; print(str(uuid.uuid4()).upper())' > "$SECRETS/guest-guid"
  [[ -f "$SECRETS/guest_ssh_ed25519" ]] || ssh-keygen -q -t ed25519 -N '' -C "$VM_NAME-host" -f "$SECRETS/guest_ssh_ed25519"
  [[ -s "$SECRETS/kcpassword" ]] || boxctl kcpassword "$SECRETS/mac-user-password" "$SECRETS/kcpassword"
  # Unique Mac identity (serial/MLB/UUID/ROM). Generated once and kept: changing it later
  # looks like a new Mac to Apple and de-registers iMessage.
  [[ -s "$SECRETS/smbios-serial" ]] || boxctl smbios "$CACHE_DIR/macserial" "$SMBIOS_MODEL" "$SECRETS"
  chmod 600 "$SECRETS"/*
  ok "identity ready (values stay in $SECRETS, mode 600)"
}

# ------------------------------------------------------------------ OpenCore + disks
build_vm() {
  step "Preparing OpenCore and the VM disk"
  [[ "$DRY_RUN" == 1 ]] && { log "[dry-run] would build OpenCore images (install/recovery/run) and a ${DISK_GB}G disk in $VMD"; return 0; }
  # nodatacow on btrfs before any image exists, or the qcow2 fragments badly
  if [[ "$(stat -f -c %T "$VMD")" == btrfs ]]; then chattr +C "$VMD" 2>/dev/null || true; fi
  [[ -f "$VMD/OVMF_CODE_4M.fd" ]] || cp "$OSXKVM/OVMF_CODE_4M.fd" "$VMD/OVMF_CODE_4M.fd"
  [[ -f "$VMD/OVMF_VARS.fd" ]] || cp "$OSXKVM/OVMF_VARS-1920x1080.fd" "$VMD/OVMF_VARS.fd"
  # Apple's SMC key is read from OSX-KVM's launcher, not shipped here.
  grep -o 'osk="[^"]*"' "$OSXKVM/OpenCore-Boot.sh" | head -1 | cut -d'"' -f2 > "$VMD/osk"
  [[ -s "$VMD/osk" ]] || die "could not read the applesmc key from OSX-KVM/OpenCore-Boot.sh"
  local raw m plist
  rm -f "$VMD"/oc.*.raw
  raw="$(mktemp -p "$VMD" oc.XXXXXX.raw)"
  qemu-img convert -O raw "$OSXKVM/OpenCore/OpenCore.qcow2" "$raw"
  export MTOOLS_SKIP_CHECK=1
  mdir -i "$raw@@1M" ::/EFI/OC/Kexts/MCEReporterDisabler.kext >/dev/null 2>&1 || warn "OpenCore image layout changed (no MCEReporterDisabler.kext)"
  for m in install recovery run; do
    plist="$VMD/config-$m.plist"
    boxctl opencore "$OSXKVM/OpenCore/config.plist" "$plist" "$m" "$SECRETS" "$SIP"
    mcopy -o -i "$raw@@1M" "$plist" ::/EFI/OC/config.plist
    mcopy -n -i "$raw@@1M" ::/EFI/OC/config.plist - | cmp -s - "$plist" || die "OpenCore config did not land in the image"
    qemu-img convert -c -O qcow2 "$raw" "$VMD/opencore-$m.qcow2"
  done
  rm -f "$raw"
  chmod 600 "$VMD"/opencore-*.qcow2 "$VMD"/config-*.plist
  ok "OpenCore images: install, recovery, run (SIP $SIP)"
}

new_disk() {
  log "creating a blank ${DISK_GB}G disk"
  rm -f "$VMD/disk.qcow2" "$VMD/base.qcow2"
  qemu-img create -q -f qcow2 "$VMD/disk.qcow2" "${DISK_GB}G"
  cp "$OSXKVM/OVMF_VARS-1920x1080.fd" "$VMD/OVMF_VARS.fd"
}

# ------------------------------------------------------------------ install-time server
GURL=""
write_serve() { # STAGE1_DRYRUN
  local token; token="$(cat "$SECRETS/prov-token")"
  GURL="http://10.0.2.2:$PROV_PORT/$token"
  umask 077
  cp "$BOX_DIR"/guest/stage1.sh "$BOX_DIR"/guest/stage2.sh "$BOX_DIR"/guest/firstboot.sh "$SERVE/"
  cp "$SECRETS/guest_ssh_ed25519.pub" "$SERVE/authorized_keys"
  cp "$SECRETS/kcpassword" "$SERVE/kcpassword"
  ln -sf "$BB_ZIP" "$SERVE/bluebubbles.zip"
  {
    printf 'DISK_BYTES=%q\n' "$DISK_BYTES"
    printf 'STAGE1_DRYRUN=%q\n' "${1:-0}"
    printf 'VM_NAME=%q\n' "$VM_NAME"
    printf 'GUEST_USER=%q\n' "$GUEST_USER"
    printf 'GUEST_FULLNAME=%q\n' "$GUEST_FULLNAME"
    printf 'GUEST_UID=%q\n' 501
    printf 'GUEST_GUID=%q\n' "$(cat "$SECRETS/guest-guid")"
    printf 'GUEST_PASSWORD=%q\n' "$(cat "$SECRETS/mac-user-password")"
    printf 'GUEST_TZ=%q\n' "$GUEST_TZ"
    printf 'BB_PASSWORD=%q\n' "$(cat "$SECRETS/bluebubbles-password")"
    printf 'SERVER_URL=%q\n' "$(server_url)"
    printf 'REPORT_URL=%q\n' "$GURL"
    printf 'TRIM_GUEST=%q\n' "$TRIM_GUEST"
    printf 'PRIVATE_API=%q\n' "$PRIVATE_API"
  } > "$SERVE/box.env"
}

SERVER_PID=""
start_server() {
  if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then return 0; fi
  local ready="$LOGS/provision-server.ready" i
  rm -f "$ready"
  python3 "$LIB/boxctl.py" serve "$SERVE" "$PROV_PORT" "$(cat "$SECRETS/prov-token")" "$EVENTS" "$ready" > >(tee -a "$LOGS/provision-server.log") 2>&1 &
  SERVER_PID=$!
  # Only this child can signal success. An unrelated listener isn't readiness.
  for ((i = 0; i < 100; i++)); do
    kill -0 "$SERVER_PID" 2>/dev/null || break
    if [[ -f "$ready" ]]; then rm -f "$ready"; return 0; fi
    sleep 0.05
  done
  die "install server could not start on 127.0.0.1:$PROV_PORT; see $LOGS/provision-server.log"
}
stop_server() {
  if [[ -n "$SERVER_PID" ]]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
    SERVER_PID=""
    rm -f "$LOGS/provision-server.ready"
  fi
}
SMOKE_DISK_CREATED=0
cleanup() {
  stop_server
  if [[ -n "${CONF_BACKUP:-}" ]]; then rm -f "$CONF_BACKUP" 2>/dev/null || true; fi
  if [[ "$SMOKE_DISK_CREATED" == 1 ]]; then
    vm_kill 20 || true
    rm -f "$VMD/disk.qcow2"
    SMOKE_DISK_CREATED=0
  fi
  if [[ "$MODE" != check && "$DRY_RUN" != 1 ]]; then
    rm -f "$VMD"/oc.*.raw "$VMD/base.qcow2.tmp" "$VMD/disk.qcow2.new" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

vm_start() { echo "$1" > "$VMD/boot-mode"; INSTALLING="${2:-1}" BOOT_MODE="$1" "$BOX_DIR/vm.sh" start; }
vm_kill() { # stop without guest cooperation (installer phases have no ssh)
  local pid i
  pid="$(vm_pid)" || { rm -f "$QMP_SOCK" "$QMP_TOOL" "$PIDFILE"; return 0; }
  boxctl powerdown "$QMP_SOCK" 2>/dev/null || true
  for ((i = 0; i < ${1:-60}; i++)); do kill -0 "$pid" 2>/dev/null || { rm -f "$QMP_SOCK" "$QMP_TOOL" "$PIDFILE"; return 0; }; sleep 1; done
  boxctl quit "$QMP_SOCK" 2>/dev/null || true
  sleep 3
  kill -0 "$pid" 2>/dev/null && kill "$pid" 2>/dev/null || true
  sleep 1
  kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
  rm -f "$QMP_SOCK" "$QMP_TOOL" "$PIDFILE"
}
shot() { boxctl shot "$QMP_TOOL" "$SHOTS/$1.png" >/dev/null 2>&1 || true; }
vnc_hint() { echo "Watch it over VNC at $BIND_ADDR:$VNC_PORT (password in $SECRETS/vnc-password; ./vm.sh vnc)"; }

# Wait for macOS Recovery, open its Terminal (Shift-Cmd-T) and type a one-line bootstrap.
recovery_run() { # SCRIPT START_EVENT
  local script="$1" event="$2" attempt from
  log "waiting for macOS Recovery to come up (about 3-5 min)"
  for attempt in 1 2 3 4 5; do
    boxctl wait-screen "$QMP_TOOL" --min 12 --max 70 --max-sat 40 --stable 8 --timeout $(( attempt == 1 ? 1200 : 120 )) \
      || { shot "recovery-timeout"; die "macOS Recovery did not appear. Screenshot: $SHOTS/recovery-timeout.png. $(vnc_hint)"; }
    shot "recovery-$attempt"
    from="$(event_lines)"
    boxctl key "$QMP_TOOL" esc
    sleep 1
    boxctl key "$QMP_TOOL" shift-meta-t
    sleep 5
    boxctl type "$QMP_TOOL" "B=$GURL; curl -fsSo /tmp/s \$B/f/$script && bash /tmp/s \$B"
    boxctl key "$QMP_TOOL" ret
    if wait_event "$event" 90 "$from"; then ok "Recovery Terminal is running $script"; return 0; fi
    shot "recovery-$attempt-after"
    warn "no answer from $script yet (attempt $attempt); retrying"
  done
  vm_kill 15
  die "could not drive Recovery Terminal (stopped stuck VM). Screenshots: $SHOTS/recovery-*.png; serial log: $VMD/serial.log. Re-run ./install.sh to retry."
}

# ------------------------------------------------------------------ install phases
phase_macos() {
  is_done macos-installed && return 0
  step "Installing macOS (unattended; downloads ~12 GB from Apple, about 30 min)"
  [[ "$DRY_RUN" == 1 ]] && { log "[dry-run] would boot Recovery, run stage1.sh (erase + startosinstall) and wait for Setup Assistant"; return 0; }
  write_serve 0
  start_server
  local from; from="$(cat "$PROGRESS/stage1-from" 2>/dev/null || echo 0)"
  if is_done stage1-started && ! wait_event prepared 0 "$from"; then
    warn "the last install stopped before staging finished; starting over"
    unmark stage1-started
  fi
  if ! is_done stage1-started; then
    vm_kill 5
    new_disk
    from="$(event_lines)"; echo "$from" > "$PROGRESS/stage1-from"
    vm_start install
    recovery_run stage1.sh stage1-start
    mark stage1-started
  elif ! vm_running; then
    log "resuming: booting the staged installer"
    vm_start install
  else
    log "resuming: the install is already running"
    boxctl key "$QMP_TOOL" shift   # wakes a blanked Setup Assistant if the install already finished
  fi
  wait_event erased 600 "$from" "stage1-error" || die "stage1 did not erase the disk; see $EVENTS. $(vnc_hint)"
  wait_event installing 120 "$from" "stage1-error" || die "startosinstall did not start; see $EVENTS"
  log "startosinstall is running; the VM reboots a few times. $(vnc_hint)"
  # Done = Setup Assistant's colourful screen (the installer screens are black).
  # Setup Assistant animates (so no stillness check) and blanks itself when idle (so --wake).
  local screen_rc=0
  boxctl wait-screen "$QMP_TOOL" --min 70 --max 255 --min-sat 30 --stable 20 --changing --wake 60 --timeout $((INSTALL_TIMEOUT_MIN * 60)) \
    --events "$EVENTS" --from-line "$from" --fail-event stage1-error || screen_rc=$?
  if (( screen_rc == 2 )); then
    die "macOS install failed; see $EVENTS. $(vnc_hint)"
  fi
  if (( screen_rc != 0 )); then
    shot install-timeout
    die "macOS install did not finish in $INSTALL_TIMEOUT_MIN min. Screenshot: $SHOTS/install-timeout.png; guest log: $EVENTS. Re-run ./install.sh to keep waiting. $(vnc_hint)"
  fi
  shot install-done
  ok "macOS is installed (Setup Assistant reached)"
  vm_kill 15
  mark macos-installed
}

phase_provision() {
  is_done provisioned && return 0
  step "Creating the user and first-boot setup from Recovery (about 3 min)"
  [[ "$DRY_RUN" == 1 ]] && { log "[dry-run] would boot Recovery and run stage2.sh"; return 0; }
  write_serve 0
  start_server
  vm_kill 30
  vm_start recovery
  local from; from="$(event_lines)"
  recovery_run stage2.sh stage2-start
  wait_event stage2-done 900 "$from" "stage2-error" || die "stage2 failed; see $EVENTS. $(vnc_hint)"
  local i
  for ((i = 0; i < 120; i++)); do vm_running || break; sleep 2; done
  vm_kill 10
  mark provisioned
}

phase_firstboot() {
  is_done firstboot && return 0
  step "First boot: BlueBubbles install and configuration (about 5-8 min)"
  [[ "$DRY_RUN" == 1 ]] && { log "[dry-run] would boot macOS and wait for firstboot.sh + BlueBubbles"; return 0; }
  write_serve 0
  start_server
  local last_stage2="" already_reported=0 last_fb_event=""
  if [[ -f "$EVENTS" ]]; then
    last_stage2="$(grep -nE '^[^ ]+ stage2-done( |$)' "$EVENTS" | tail -1 | cut -d: -f1 || true)"
    if [[ -n "$last_stage2" ]]; then
      if tail -n +"$((last_stage2 + 1))" "$EVENTS" | grep -qE '^[^ ]+ firstboot-done( |$)'; then
        already_reported=1
      fi
      last_fb_event="$(tail -n +"$((last_stage2 + 1))" "$EVENTS" | grep -oE '^[^ ]+ (firstboot-start|firstboot-done|firstboot-error)( |$)' | tail -1 | awk '{print $2}' || true)"
    fi
  fi
  local from; from="$(event_lines)"
  if (( ! already_reported )) && vm_running && [[ "$last_fb_event" == firstboot-error ]]; then
    log "restarting VM to retry failed firstboot"
    "$BOX_DIR/vm.sh" stop
  fi
  vm_running || vm_start run
  if (( ! already_reported )); then
    wait_event firstboot-done 2400 "$from" "firstboot-error" || die "first boot did not finish; see $EVENTS and, in the guest, /Library/imessage-box/firstboot.log (./vm.sh ssh). $(vnc_hint)"
    tail -n +"$((from + 1))" "$EVENTS" | grep -qE '^[^ ]+ permissions-manual' && warn "BlueBubbles still needs Full Disk Access: grant it over VNC (README, 'SIP and permissions')"
  else
    log "firstboot already completed; verifying BlueBubbles and ssh"
  fi
  local i
  for ((i = 0; i < 150; i++)); do bb_api ping 2>/dev/null | grep -q pong && break; sleep 2; done
  bb_api ping 2>/dev/null | grep -q pong || die "BlueBubbles does not answer on $(local_addr):$BB_PORT. $(vnc_hint)"
  timeout 30 "${GSSH[@]}" true || die "guest ssh is not answering on 127.0.0.1:$SSH_PORT. $(vnc_hint)"
  ok "BlueBubbles answers on $(local_addr):$BB_PORT"
  mark firstboot
}

# qcow2_backing IMAGE: print the resolved backing path for a qcow2 image (empty
# if standalone), or return non-zero if IMAGE is not a readable qcow2 image.
qcow2_backing() {
  local img="$1" info
  info="$(qemu-img info --output=json "$img" 2>/dev/null)" || return 1
  python3 -c '
import json, os, sys
try:
    d = json.loads(sys.argv[1])
except ValueError:
    sys.exit(1)
if not isinstance(d, dict) or d.get("format") != "qcow2":
    sys.exit(1)
bf = d.get("backing-filename") or ""
if not bf:
    sys.exit(0)
full = d.get("full-backing-filename") or os.path.join(os.path.dirname(os.path.realpath(sys.argv[2])), bf)
print(os.path.realpath(full))
' "$info" "$img"
}

phase_snapshot() {
  [[ "$SNAPSHOT" == 1 ]] || return 0
  is_done snapshot && return 0
  step "Saving the clean install as the base image"
  [[ "$DRY_RUN" == 1 ]] && { log "[dry-run] would stop the VM and turn disk.qcow2 into base.qcow2 + overlay"; return 0; }
  "$BOX_DIR/vm.sh" stop
  rm -f "$VMD/base.qcow2.tmp" "$VMD/disk.qcow2.new"
  local base_backing="" disk_backing="" base_real="" base_ok=0 disk_ok=0
  if [[ -f "$VMD/base.qcow2" ]]; then
    if base_backing="$(qcow2_backing "$VMD/base.qcow2")" && [[ -z "$base_backing" ]] && qemu-img check -q "$VMD/base.qcow2" >/dev/null 2>&1; then
      base_ok=1
      base_real="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$VMD/base.qcow2")"
    fi
  fi
  if [[ -f "$VMD/disk.qcow2" ]]; then
    if disk_backing="$(qcow2_backing "$VMD/disk.qcow2")"; then
      disk_ok=1
    fi
  fi
  if (( base_ok )); then
    if (( disk_ok )) && [[ "$disk_backing" == "$base_real" ]] && qemu-img check -q "$VMD/disk.qcow2" >/dev/null 2>&1; then
      log "resuming interrupted snapshot: keeping existing base.qcow2 and thin overlay"
      chmod 444 "$VMD/base.qcow2"
    else
      log "resuming interrupted snapshot: recreating thin overlay from existing base.qcow2"
      (
        cd "$VMD"
        chmod 444 base.qcow2
        qemu-img create -q -f qcow2 -b base.qcow2 -F qcow2 disk.qcow2.new
        mv -f disk.qcow2.new disk.qcow2
      )
    fi
  else
    if [[ -f "$VMD/base.qcow2" ]]; then
      if (( disk_ok )) && [[ -z "$disk_backing" ]]; then
        warn "removing invalid existing base.qcow2; recreating from standalone disk.qcow2"
        rm -f "$VMD/base.qcow2"
      else
        die "existing $VMD/base.qcow2 is invalid or not standalone, and $VMD/disk.qcow2 is not a standalone disk; refusing to overwrite base.qcow2"
      fi
    fi
    [[ -f "$VMD/disk.qcow2" ]] || die "missing VM disk image ($VMD/disk.qcow2)"
    (( disk_ok )) || die "VM disk image ($VMD/disk.qcow2) is unreadable or not a qcow2 image"
    [[ -z "$disk_backing" ]] || die "$VMD/disk.qcow2 depends on missing backing image ($disk_backing); refusing to overwrite base.qcow2"
    local free_gb disk_gb need_compress_gb before
    free_gb=$(( $(df -P -k "$VMD" | awk 'NR==2{print $4}') / 1024 / 1024 ))
    disk_gb=$(( ($(du -k "$VMD/disk.qcow2" | cut -f1) + 1048575) / 1048576 ))
    need_compress_gb=$(( disk_gb + 2 ))
    before="$(du -h "$VMD/disk.qcow2" | cut -f1)"
    if [[ "$COMPRESS_BASE" == 1 ]] && (( free_gb >= need_compress_gb )); then
      log "compressing read-only base image ($before, zstd, 16 coroutines)..."
      (
        cd "$VMD"
        if ! qemu-img convert -m 16 -c -o compression_type=zstd -O qcow2 disk.qcow2 base.qcow2.tmp 2>/dev/null; then
          qemu-img convert -m 16 -c -O qcow2 disk.qcow2 base.qcow2.tmp
        fi
        qemu-img check -q base.qcow2.tmp
        chmod 444 base.qcow2.tmp
        mv -f base.qcow2.tmp base.qcow2
        qemu-img create -q -f qcow2 -b base.qcow2 -F qcow2 disk.qcow2.new
        mv -f disk.qcow2.new disk.qcow2
      )
    else
      [[ "$COMPRESS_BASE" == 1 ]] && warn "only ${free_gb} GB free (need ~${need_compress_gb} GB to compress a ${before} disk); skipping base image compression"
      (
        cd "$VMD"
        mv -f disk.qcow2 base.qcow2
        chmod 444 base.qcow2
        qemu-img create -q -f qcow2 -b base.qcow2 -F qcow2 disk.qcow2.new
        mv -f disk.qcow2.new disk.qcow2
      )
    fi
    ok "base image saved ($before -> $(du -h "$VMD/base.qcow2" | cut -f1)); ./vm.sh reset returns here"
  fi
  cp -f "$VMD/OVMF_VARS.fd" "$VMD/OVMF_VARS.base.fd"
  mark snapshot
}

phase_service() {
  [[ "$DRY_RUN" == 1 ]] || echo run > "$VMD/boot-mode"
  if [[ "$SERVICE" == 1 ]] && have systemctl && [[ -d /run/systemd/system ]]; then
    step "Installing systemd unit $VM_NAME.service"
    local unit="/etc/systemd/system/$VM_NAME.service" body
    if ! validate_unit_config; then
      restore_conf_updates
      die "invalid systemd unit/cgroup configuration in $BOX_CONF"
    fi
    if ! body="$(render_systemd_unit)"; then
      restore_conf_updates
      die "could not render systemd unit"
    fi
    if [[ "$DRY_RUN" == 1 ]]; then printf '  [dry-run] would write %s:\n%s\n' "$unit" "$body"; return 0; fi
    apply_systemd_unit install restore_conf_updates
  else
    if [[ "$SERVICE" == 1 ]]; then
      warn "systemd is not available on this host; skipping $VM_NAME.service install (the VM will not auto-start at boot). Falling back to manual start with ./vm.sh start (pass --no-service to silence this warning)."
    fi
    if [[ "$DRY_RUN" != 1 ]] && vm_running && ! vm_runtime_matches; then
      log "restarting $VM_NAME to apply updated configuration"
      "$BOX_DIR/vm.sh" stop
      if ! "$BOX_DIR/vm.sh" start; then
        restore_conf_updates
        if "$BOX_DIR/vm.sh" start >/dev/null 2>&1; then
          die "failed to restart $VM_NAME with updated configuration; restored previous $BOX_CONF and VM"
        fi
        die "failed to restart $VM_NAME with updated configuration (restored previous $BOX_CONF, but could not restart VM)"
      fi
    elif [[ "$DRY_RUN" == 1 ]]; then
      run "$BOX_DIR/vm.sh" start
    elif ! "$BOX_DIR/vm.sh" start; then
      restore_conf_updates
      die "failed to start $VM_NAME with updated configuration"
    fi
  fi
}

sync_guest_private_api() {
  [[ -n "$PAPI_FLAG" ]] || return 0
  local st=""
  st="$("$BOX_DIR/vm.sh" private-api status 2>/dev/null || true)"
  if [[ "$PAPI_FLAG" == 1 ]]; then
    [[ "$st" == *"on (helper connected)"* ]] && return 0
    "$BOX_DIR/vm.sh" private-api on
  else
    [[ "$st" == "Private API: off"* ]] && return 0
    "$BOX_DIR/vm.sh" private-api off
  fi
}

smoke_test() {
  step "Smoke test: boot macOS Recovery and run stage1 in dry-run mode"
  smoke_guard
  [[ "$DRY_RUN" == 1 ]] && { log "[dry-run] would boot Recovery and run stage1.sh with STAGE1_DRYRUN=1"; return 0; }
  write_serve 1
  start_server
  vm_kill 5
  SMOKE_DISK_CREATED=1
  new_disk
  vm_start install
  local from; from="$(event_lines)"
  recovery_run stage1.sh stage1-start
  wait_event stage1-dryrun-ok 120 "$from" "stage1-error" || die "stage1 dry run failed; see $EVENTS"
  grep -E '^[^ ]+ (disk-found|installer|stage1-dryrun-ok) ' "$EVENTS" | tail -3
  shot smoke-done
  vm_kill 20
  rm -f "$VMD/disk.qcow2"
  SMOKE_DISK_CREATED=0
  unmark stage1-started
  ok "smoke test passed: KVM boots macOS Recovery, the Terminal automation works, the VM disk and installer are visible"
}

# ------------------------------------------------------------------ main
if [[ -z "$GUEST_TZ" ]]; then
  GUEST_TZ="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
  if [[ -z "$GUEST_TZ" && -L /etc/localtime ]]; then
    GUEST_TZ="$(readlink /etc/localtime 2>/dev/null | sed 's|.*/zoneinfo/||' || true)"
  fi
  if [[ -z "$GUEST_TZ" && -r /etc/timezone ]]; then
    GUEST_TZ="$(head -1 /etc/timezone 2>/dev/null | tr -d '[:space:]' || true)"
  fi
  GUEST_TZ="${GUEST_TZ%%$'\n'*}"
fi
preflight
[[ "$MODE" == check ]] && exit 0
[[ "$DISK_GB" =~ ^[1-9][0-9]*$ ]] && DISK_BYTES=$((DISK_GB * GB))
if (( ! BIND_DEFERRED )); then
  [[ "$DRY_RUN" == 1 ]] || save_conf_updates
fi
deps
if (( BIND_DEFERRED )); then
  BIND_ADDR="$(resolve_bind_addr "$BIND_SPEC")"
  CONF_UPDATES+=("BIND_ADDR=$BIND_ADDR")
  if [[ "$BIND_SPEC" == lan ]]; then
    warn "BIND_ADDR=$BIND_ADDR (LAN): keep port $BB_PORT firewalled from the public internet"
  fi
  if have ip && ! bind_addr_assigned "$BIND_ADDR"; then
    die "BIND_ADDR $BIND_ADDR is not on any local interface (check 'ip -br addr' or update BIND_ADDR in box.conf)"
  fi
  validate_unit_config || die "invalid configuration after resolving --bind $BIND_SPEC"
  save_conf_updates
fi
kvm_tuning
downloads
secrets_gen
is_done vm-built || { build_vm; mark vm-built; }
if [[ "$MODE" == smoke ]]; then smoke_test; exit 0; fi
phase_macos
phase_provision
phase_firstboot
phase_snapshot
phase_service
[[ "$DRY_RUN" == 1 ]] && { ok "dry run finished; nothing was changed"; exit 0; }
step "Done"
if [[ "$SNAPSHOT" == 1 ]] || ! bb_api ping 2>/dev/null | grep -q pong; then
  log "waiting for the VM to boot and BlueBubbles to answer"
  for _ in $(seq 1 90); do bb_api ping 2>/dev/null | grep -q pong && break; sleep 2; done
fi
sync_guest_server_address 60 || die "could not update BlueBubbles server_address in guest (check guest SSH and re-run ./vm.sh apply-config)"
sync_guest_private_api
"$BOX_DIR/status.sh" || true
cat <<EOF

Next: sign in to iMessage (needs your Apple ID and the code Apple sends to your iPhone):
  ./signin.sh

BlueBubbles client settings: URL $(server_url), password in $SECRETS/bluebubbles-password
EOF
if [[ ! -f "$BOX_CONF" && "$BIND_ADDR" == 127.0.0.1 ]]; then
  echo "Tip: bound to 127.0.0.1 by default. For phone access over Tailscale/WireGuard, re-run './install.sh --bind tailscale' (or set BIND_ADDR in box.conf and run './vm.sh apply-config')."
fi
