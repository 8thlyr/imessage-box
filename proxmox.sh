#!/usr/bin/env bash
# Proxmox VE nested virtualization helper for a Linux guest running imessage-box.
#
#   ./proxmox.sh check [--vmid ID] [--mode auto|host|guest]
#                                  Read-only host/guest readiness check (changes nothing).
#   ./proxmox.sh plan <vmid>       Dry-run: show the exact qm set command needed for a VM.
#   ./proxmox.sh apply <vmid> [--dry-run]
#                                  Apply CPU passthrough (cpu=host) and KVM (kvm=1 if off)
#                                  on a STOPPED VM, preserving unrelated CPU/VM config.
#                                  Never modifies host kernel modules or reboots anything.
#   ./proxmox.sh guide             Print Intel/AMD nested KVM and Debian VM (not LXC) guide.
#
# Honors BOX_CONF and STATE_DIR from lib/common.sh. Modifying apply runs serialize with
# ./install.sh via flock on $STATE_DIR/install.lock. See docs/proxmox.md for full details.
set -euo pipefail
. "$(dirname "$0")/lib/common.sh"

SYSROOT="${IMESSAGE_BOX_SYSROOT:-}"

usage() { sed -n '2,14p' "$0"; }

validate_vmid() {
  local id="$1"
  if [[ ! "$id" =~ ^[1-9][0-9]{2,8}$ ]]; then
    die "invalid VMID '$id' (expected integer 100-999999999)"
  fi
}

cpuinfo_flags() {
  [[ -r "${SYSROOT}/proc/cpuinfo" ]] || return 0
  grep -m1 '^flags' "${SYSROOT}/proc/cpuinfo" 2>/dev/null || true
}

cpuinfo_vendor() {
  local flags="$1" vendor_line=""
  if grep -qw vmx <<<"$flags"; then echo intel; return 0; fi
  if grep -qw svm <<<"$flags"; then echo amd; return 0; fi
  if [[ -r "${SYSROOT}/proc/cpuinfo" ]]; then
    vendor_line="$(grep -m1 '^vendor_id' "${SYSROOT}/proc/cpuinfo" 2>/dev/null || true)"
    case "$vendor_line" in
      *GenuineIntel*) echo intel; return 0 ;;
      *AuthenticAMD*) echo amd; return 0 ;;
    esac
  fi
  echo unknown
}

detect_virt() {
  local v=""
  if have systemd-detect-virt; then
    v="$(systemd-detect-virt 2>/dev/null || true)"
  fi
  [[ "$v" == none ]] && v=""
  echo "$v"
}

detect_container() {
  local c="" v=""
  if have systemd-detect-virt; then
    c="$(systemd-detect-virt --container 2>/dev/null || true)"
    [[ "$c" == none ]] && c=""
  fi
  if [[ -z "$c" ]]; then
    v="$(detect_virt)"
    case "$v" in
      lxc|lxc-libvirt|openvz|docker|podman|systemd-nspawn) c="$v" ;;
    esac
  fi
  echo "$c"
}

is_proxmox_host() {
  have qm || [[ -d "${SYSROOT}/etc/pve" ]]
}

print_nested_kvm_guide() {
  local vendor="${1:-both}"
  cat <<'EOF'
Manual Proxmox VE host nested KVM steps (never run automatically; no auto-reboot):
EOF
  if [[ "$vendor" == intel || "$vendor" == both ]]; then
    cat <<'EOF'
  Intel CPU (kvm_intel):
    cat /sys/module/kvm_intel/parameters/nested        # want Y or 1
    echo "options kvm-intel nested=Y" > /etc/modprobe.d/imessage-box-nested.conf
    # Reload only when ALL VMs are stopped (or reboot the Proxmox node at a maintenance window):
    modprobe -r kvm_intel && modprobe kvm_intel
EOF
  fi
  if [[ "$vendor" == amd || "$vendor" == both ]]; then
    cat <<'EOF'
  AMD CPU (kvm_amd):
    cat /sys/module/kvm_amd/parameters/nested          # want 1 or Y
    echo "options kvm-amd nested=1" > /etc/modprobe.d/imessage-box-nested.conf
    # Reload only when ALL VMs are stopped (or reboot the Proxmox node at a maintenance window):
    modprobe -r kvm_amd && modprobe kvm_amd
EOF
  fi
}

print_vm_guide() {
  cat <<'EOF'
Recommended Proxmox VE guest for imessage-box (Debian VM, NOT LXC):
  - Use a full QEMU/KVM Linux VM (Debian 12/13 x86_64). Do NOT use an LXC container:
    LXC shares the host kernel and lacks clean nested KVM/macOS QEMU isolation.
  - CPU: type 'host' (passes vmx/svm + avx2), 2-4 vCPUs (4 speeds up macOS install), kvm=1.
  - RAM: 6144 MB+ recommended (or 5120 MB with './install.sh --lean'), balloon=0 recommended.
  - Disk: 50-64 GB virtio-scsi with discard enabled (install peaks ~32 GB NVMe, ~11 GB final).
  - After './proxmox.sh apply <vmid>' on a stopped VM, cold-start with 'qm start <vmid>'
    (an in-guest reboot does not apply QEMU CPU model changes).
  - Inside the Debian VM, run './proxmox.sh check' then './install.sh --check' and './install.sh'.
  - Reference: docs/proxmox.md
EOF
}

# Parse qm config and pending text using Python 3.8+ stdlib; outputs KEY=VALUE lines safely.
parse_qm_config() {
  local cfg="$1" min_mem="$2" pending="$3"
  python3 - "$cfg" "$min_mem" "$pending" <<'PY'
import re
import sys

cfg_text = sys.argv[1]
min_mem = int(sys.argv[2])
pending_text = sys.argv[3]

kv = {}
in_section = False
for raw in cfg_text.splitlines():
    line = raw.strip()
    if not line or line.startswith("#"):
        continue
    if line.startswith("[") and line.endswith("]"):
        in_section = True
        continue
    if in_section or ":" not in line:
        continue
    k, v = line.split(":", 1)
    kv[k.strip()] = v.strip()

has_pending = any(re.match(r"^(?:new|del) [A-Za-z0-9_-]+:", line) for line in pending_text.splitlines())

def is_truthy(val):
    return val.lower() in ("1", "yes", "true", "on")

def is_falsy(val):
    return val.lower() in ("0", "no", "false", "off")

is_template = is_truthy(kv.get("template", ""))
vm_lock = kv.get("lock", "")
current_cpu = kv.get("cpu", "")
current_kvm = kv.get("kvm", "")

blocking_flags = {"-vmx", "-svm", "-nested-virt", "-avx2"}

def normalize_cpu(val):
    if not val:
        return "host", True
    parts = [p.strip() for p in val.split(",") if p.strip()]
    new_parts = []
    seen_cputype = False
    removed_blocking = False
    orig_cputype = None

    for idx, part in enumerate(parts):
        if "=" not in part and idx == 0:
            orig_cputype = part
            seen_cputype = True
            new_parts.append("host")
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            k_s = k.strip()
            v_s = v.strip()
            if k_s == "cputype":
                orig_cputype = v_s
                seen_cputype = True
                new_parts.append("cputype=host")
            elif k_s == "flags":
                flags = [f.strip() for f in v_s.split(";") if f.strip()]
                kept = []
                for f in flags:
                    if f.lower() in blocking_flags:
                        removed_blocking = True
                    else:
                        kept.append(f)
                if kept:
                    new_parts.append("flags=" + ";".join(kept))
            else:
                new_parts.append(part)
        else:
            new_parts.append(part)

    if not seen_cputype:
        new_parts.insert(0, "host")
        changed = True
    else:
        changed = (orig_cputype != "host") or removed_blocking

    desired = ",".join(new_parts)
    return desired, changed

desired_cpu, cpu_changed = normalize_cpu(current_cpu)
kvm_changed = bool(current_kvm) and is_falsy(current_kvm)

advisories = []
if has_pending:
    advisories.append("VM has pending Proxmox config changes; stop and cold-start or review 'qm pending'")
ostype = kv.get("ostype", "")
if ostype and not ostype.startswith("l2"):
    advisories.append(f"ostype is '{ostype}' (expected Linux l26/l24 for a Debian guest VM)")
args = kv.get("args", "")
if " -cpu" in f" {args}":
    advisories.append("custom 'args:' contains '-cpu', which can override Proxmox 'cpu:' (not modified automatically; review manually)")
mem_raw = kv.get("memory", "")
if mem_raw.isdigit():
    mem_mb = int(mem_raw)
    if mem_mb < min_mem:
        advisories.append(f"VM memory is {mem_mb} MB (recommend >= {min_mem} MB for Linux + macOS; or use './install.sh --lean')")
cores = int(kv["cores"]) if kv.get("cores", "").isdigit() else 1
sockets = int(kv["sockets"]) if kv.get("sockets", "").isdigit() else 1
if ("cores" in kv or "sockets" in kv) and (cores * sockets) < 2:
    advisories.append(f"VM has {cores * sockets} vCPU (recommend 2-4 vCPUs)")

print(f"IS_TEMPLATE={1 if is_template else 0}")
print(f"VM_LOCK={vm_lock}")
print(f"CURRENT_CPU={current_cpu}")
print(f"DESIRED_CPU={desired_cpu}")
print(f"CPU_CHANGED={1 if cpu_changed else 0}")
print(f"CURRENT_KVM={current_kvm}")
print(f"KVM_CHANGED={1 if kvm_changed else 0}")
for adv in advisories:
    print(f"ADVISORY={adv}")
PY
}

# Load VM state & plan into caller variables (VM_STATUS, IS_TEMPLATE, CURRENT_CPU,
# DESIRED_CPU, CPU_CHANGED, CURRENT_KVM, KVM_CHANGED, VM_ADVISORIES).
inspect_vm_state() {
  local vmid="$1" cfg="" pending="" st_out="" line="" min_mem=$((RAM_MB + 1024))
  have qm || die "'qm' command not found; run VM plan/apply on a Proxmox VE host"
  validate_vmid "$vmid"
  if ! cfg="$(qm config "$vmid" --current 2>&1)"; then
    if have pct && pct config "$vmid" >/dev/null 2>&1; then
      die "ID $vmid is an LXC container, not a QEMU/KVM VM. imessage-box requires a full Linux VM (e.g. Debian 12/13 x86_64), not an LXC container. See './proxmox.sh guide' and docs/proxmox.md."
    fi
    die "could not read VM $vmid config via 'qm config $vmid --current': $cfg"
  fi
  pending="$(qm pending "$vmid" 2>&1)" || die "could not read VM $vmid pending config via 'qm pending $vmid': $pending"
  st_out="$(qm status "$vmid" 2>&1)" || die "could not read VM $vmid status via 'qm status $vmid': $st_out"
  VM_STATUS="$(awk '/^status:/{print $2; exit}' <<<"$st_out")"
  [[ -n "$VM_STATUS" ]] || VM_STATUS="unknown"

  IS_TEMPLATE=0
  VM_LOCK=""
  CURRENT_CPU=""
  DESIRED_CPU="host"
  CPU_CHANGED=0
  CURRENT_KVM=""
  KVM_CHANGED=0
  VM_ADVISORIES=()

  local parsed
  parsed="$(parse_qm_config "$cfg" "$min_mem" "$pending")"
  while IFS= read -r line; do
    case "$line" in
      IS_TEMPLATE=*) IS_TEMPLATE="${line#*=}" ;;
      VM_LOCK=*)     VM_LOCK="${line#*=}" ;;
      CURRENT_CPU=*) CURRENT_CPU="${line#*=}" ;;
      DESIRED_CPU=*) DESIRED_CPU="${line#*=}" ;;
      CPU_CHANGED=*) CPU_CHANGED="${line#*=}" ;;
      CURRENT_KVM=*) CURRENT_KVM="${line#*=}" ;;
      KVM_CHANGED=*) KVM_CHANGED="${line#*=}" ;;
      ADVISORY=*)    VM_ADVISORIES+=("${line#*=}") ;;
    esac
  done <<<"$parsed"
}

format_qm_cmd() {
  local vmid="$1"
  QM_CMD=(qm set "$vmid")
  if [[ "$CPU_CHANGED" == 1 ]]; then QM_CMD+=(--cpu "$DESIRED_CPU"); fi
  if [[ "$KVM_CHANGED" == 1 ]]; then QM_CMD+=(--kvm 1); fi
}

print_vm_summary() {
  local vmid="$1" adv
  log "VM $vmid: status=$VM_STATUS, cpu=${CURRENT_CPU:-<default>}, kvm=${CURRENT_KVM:-<default:1>}"
  if [[ -n "$VM_LOCK" ]]; then
    warn "VM $vmid is currently locked (lock: $VM_LOCK); wait for the Proxmox task to finish before running apply"
  fi
  for adv in "${VM_ADVISORIES[@]}"; do
    warn "VM $vmid: $adv"
  done
}

check_host() {
  local vmid="${1:-}" fail=0 flags vendor kvm_mod nested_path nested_val
  step "Proxmox VE host readiness check (read-only)"
  [[ "$(uname -s)" == Linux && "$(uname -m)" == x86_64 ]] || die "needs Linux on x86_64 (found $(uname -s) $(uname -m))"
  if ! have qm; then
    warn "'qm' command not found in PATH (not a Proxmox VE host, or PATH is missing /usr/sbin)"
    fail=1
  else
    ok "qm CLI available"
  fi
  flags="$(cpuinfo_flags)"
  vendor="$(cpuinfo_vendor "$flags")"
  if ! grep -qwE 'vmx|svm' <<<"$flags"; then
    warn "physical CPU does not expose Intel VT-x (vmx) or AMD-V (svm); enable hardware virtualization in BIOS/UEFI"
    fail=1
  else
    ok "hardware virtualization extensions present ($vendor)"
  fi
  if ! grep -qw avx2 <<<"$flags"; then
    warn "physical CPU lacks AVX2, which macOS Ventura requires inside the nested guest"
    fail=1
  else
    ok "AVX2 supported"
  fi
  if [[ ! -e "${SYSROOT}/dev/kvm" ]]; then
    warn "/dev/kvm is missing on this host"
    fail=1
  else
    ok "/dev/kvm present"
  fi
  case "$vendor" in
    intel) kvm_mod="kvm_intel" ;;
    amd)   kvm_mod="kvm_amd" ;;
    *)     kvm_mod="" ;;
  esac
  if [[ -n "$kvm_mod" ]]; then
    nested_path="${SYSROOT}/sys/module/${kvm_mod}/parameters/nested"
    if [[ -r "$nested_path" ]]; then
      nested_val="$(tr -d '[:space:]' < "$nested_path")"
      if [[ "$nested_val" == Y || "$nested_val" == y || "$nested_val" == 1 ]]; then
        ok "host nested KVM enabled (${kvm_mod}.nested=${nested_val})"
      else
        warn "host nested KVM is DISABLED (${kvm_mod}.nested=${nested_val})"
        print_nested_kvm_guide "$vendor" >&2
        fail=1
      fi
    else
      warn "could not read ${nested_path} (is ${kvm_mod} loaded?)"
      print_nested_kvm_guide "$vendor" >&2
      fail=1
    fi
  fi

  if [[ -n "$vmid" ]]; then
    if ! have qm; then
      warn "cannot inspect VM $vmid without qm"
      fail=1
    else
      inspect_vm_state "$vmid"
      print_vm_summary "$vmid"
      if [[ "$IS_TEMPLATE" == 1 ]]; then
        warn "VM $vmid is a template (template: 1); clone it to a regular Linux VM first"
        fail=1
      fi
      if [[ "$CPU_CHANGED" == 1 || "$KVM_CHANGED" == 1 ]]; then
        format_qm_cmd "$vmid"
        warn "VM $vmid needs nested-virt config update: ${QM_CMD[*]}"
        log "preview with './proxmox.sh plan $vmid', then stop the VM and run './proxmox.sh apply $vmid'"
        fail=1
      fi
      if (( ${#VM_ADVISORIES[@]} )); then
        warn "VM $vmid has blocking settings issues (above); fix them before using it with imessage-box"
        fail=1
      fi
      if [[ "$IS_TEMPLATE" == 0 && "$CPU_CHANGED" == 0 && "$KVM_CHANGED" == 0 && ${#VM_ADVISORIES[@]} -eq 0 ]]; then
        ok "VM $vmid CPU/KVM settings are ready for nested virtualization"
      fi
    fi
  fi

  if (( fail )); then
    die "Proxmox VE host checks found issues (above); no host or VM settings were modified"
  fi
  ok "Proxmox VE host is ready for nested imessage-box guests"
}

check_guest() {
  local fail=0 container virt flags vendor kvm_mod avail_mb ig
  step "Linux guest readiness check for Proxmox VE nested virtualization (read-only)"
  [[ "$(uname -s)" == Linux && "$(uname -m)" == x86_64 ]] || die "needs Linux on x86_64 (found $(uname -s) $(uname -m))"
  container="$(detect_container)"
  if [[ -n "$container" ]]; then
    warn "detected container environment ($container), not a QEMU/KVM VM"
    print_vm_guide >&2
    die "imessage-box cannot run safely in an LXC/container environment; create a Debian QEMU/KVM VM instead"
  fi
  virt="$(detect_virt)"
  if [[ -n "$virt" ]]; then
    log "detected virtualization: $virt"
  else
    log "virtualization: none (bare metal or hidden hypervisor)"
  fi
  flags="$(cpuinfo_flags)"
  vendor="$(cpuinfo_vendor "$flags")"
  if ! grep -qwE 'vmx|svm' <<<"$flags"; then
    warn "guest CPU does not expose Intel VT-x (vmx) or AMD-V (svm)"
    log "on the Proxmox VE host:"
    log "  1. Verify host nested KVM: ./proxmox.sh check"
    log "  2. Stop this VM cleanly, preview with './proxmox.sh plan <vmid>', apply with './proxmox.sh apply <vmid>'"
    log "  3. Cold-start the VM ('qm start <vmid>'; an in-guest reboot does not apply CPU model changes)"
    fail=1
  else
    ok "nested virtualization flag present ($vendor)"
  fi
  if ! grep -qw avx2 <<<"$flags"; then
    warn "guest CPU lacks AVX2, which macOS Ventura requires"
    log "if the physical Proxmox host CPU supports AVX2, ensure VM CPU type is 'host' ('./proxmox.sh plan <vmid>' on the host)"
    fail=1
  else
    ok "AVX2 flag present"
  fi
  if [[ ! -e "${SYSROOT}/dev/kvm" ]]; then
    kvm_mod="kvm_intel"
    [[ "$vendor" == amd ]] && kvm_mod="kvm_amd"
    warn "/dev/kvm is missing in guest; try 'sudo modprobe $kvm_mod' (if that fails, verify Proxmox host nested KVM and VM 'cpu: host')"
    fail=1
  elif [[ ! ( -r "${SYSROOT}/dev/kvm" && -w "${SYSROOT}/dev/kvm" ) ]]; then
    warn "no read/write access to /dev/kvm; run 'sudo usermod -aG kvm $(id -un)' and re-login"
    fail=1
  else
    ok "/dev/kvm present and accessible"
  fi
  if [[ -r "${SYSROOT}/sys/module/kvm/parameters/ignore_msrs" ]]; then
    ig="$(tr -d '[:space:]' < "${SYSROOT}/sys/module/kvm/parameters/ignore_msrs")"
    if [[ "$ig" == Y || "$ig" == 1 ]]; then
      ok "guest kvm.ignore_msrs=$ig"
    else
      log "guest kvm.ignore_msrs=$ig (./install.sh configures ignore_msrs=1 report_ignored_msrs=0 automatically)"
    fi
  fi
  if [[ -r "${SYSROOT}/proc/meminfo" ]]; then
    avail_mb="$(awk '/MemAvailable/{print int($2/1024)}' "${SYSROOT}/proc/meminfo")"
    if [[ -n "$avail_mb" ]] && (( avail_mb < RAM_MB + 512 )); then
      warn "only ${avail_mb} MB RAM available (imessage-box wants RAM_MB=$RAM_MB + ~512 MB overhead; allocate >= 6144 MB to this VM or run './install.sh --lean')"
      fail=1
    elif [[ -n "$avail_mb" ]]; then
      ok "guest RAM available: ${avail_mb} MB (config RAM_MB=$RAM_MB)"
    fi
  fi
  if (( fail )); then
    die "guest readiness checks found issues (above); see docs/proxmox.md"
  fi
  ok "guest VM is ready for nested KVM; next run './install.sh --check' and './install.sh'"
}

cmd_plan() {
  local vmid="$1"
  step "Proxmox VM $vmid nested-virt dry-run plan"
  inspect_vm_state "$vmid"
  print_vm_summary "$vmid"
  if [[ "$IS_TEMPLATE" == 1 ]]; then
    die "VM $vmid is a template (template: 1); clone it to a regular Linux VM first"
  fi
  if [[ "$CPU_CHANGED" == 0 && "$KVM_CHANGED" == 0 ]]; then
    ok "VM $vmid already has supported CPU passthrough/KVM settings; no changes needed"
    return 0
  fi
  format_qm_cmd "$vmid"
  printf '  [dry-run] %s\n' "${QM_CMD[*]}" >&2
  if [[ "$VM_STATUS" != stopped ]]; then
    warn "VM $vmid is currently '$VM_STATUS'; stop it cleanly first ('qm shutdown $vmid' or 'qm stop $vmid') before running './proxmox.sh apply $vmid'"
  else
    log "VM $vmid is stopped; run './proxmox.sh apply $vmid' to apply these changes"
  fi
  log "unrelated VM settings and host kernel modules will not be touched; no automatic start/reboot"
}

cmd_apply() {
  local vmid="$1" dry="$2"
  if [[ "$dry" == 1 ]]; then
    cmd_plan "$vmid"
    return 0
  fi
  step "Applying Proxmox VM $vmid nested-virt CPU/KVM settings"
  inspect_vm_state "$vmid"
  print_vm_summary "$vmid"
  if [[ "$IS_TEMPLATE" == 1 ]]; then
    die "VM $vmid is a template (template: 1); clone it to a regular Linux VM first"
  fi
  if [[ -n "$VM_LOCK" ]]; then
    die "refusing to modify VM $vmid while locked (lock: $VM_LOCK). Wait for the Proxmox task to finish (or verify with 'qm config $vmid'), then re-run './proxmox.sh apply $vmid'."
  fi
  if [[ "$VM_STATUS" != stopped ]]; then
    die "refusing to modify VM $vmid while status is '$VM_STATUS' (must be stopped). Stop it cleanly first (e.g. 'qm shutdown $vmid'), then re-run './proxmox.sh apply $vmid'. No automatic shutdown/reboot is performed."
  fi

  # Serialize modifying operations with ./install.sh via $STATE_DIR/install.lock.
  (umask 077; mkdir -p "$STATE_DIR")
  if have flock; then
    exec 9>"$STATE_DIR/install.lock"
    flock -n 9 || die "another modifying operation or ./install.sh is already running (lock: $STATE_DIR/install.lock)"
  fi

  # Re-verify status and config under lock.
  inspect_vm_state "$vmid"
  [[ "$IS_TEMPLATE" == 0 ]] || die "VM $vmid is now a template; aborting"
  [[ -z "$VM_LOCK" ]] || die "VM $vmid is now locked (lock: $VM_LOCK); aborting"
  [[ "$VM_STATUS" == stopped ]] || die "VM $vmid status changed to '$VM_STATUS' before apply; aborting"
  if [[ "$CPU_CHANGED" == 0 && "$KVM_CHANGED" == 0 ]]; then
    ok "VM $vmid already has supported CPU passthrough/KVM settings; no changes needed"
    return 0
  fi

  format_qm_cmd "$vmid"
  log "running: ${QM_CMD[*]}"
  # Close lock FD before executing qm so no child inherits install.lock.
  "${QM_CMD[@]}" 9>&-
  ok "updated VM $vmid (${QM_CMD[*]})"
  log "next steps (manual; no automatic start/reboot or host module changes):"
  log "  1. Verify host nested KVM: ./proxmox.sh check"
  log "  2. Cold-start the VM: qm start $vmid"
  log "  3. Inside the Debian guest: ./proxmox.sh check && ./install.sh --check"
}

# ------------------------------------------------------------------ CLI
CMD="check"
MODE="auto"
VMID=""
APPLY_DRY=0

if (( $# )) && [[ "$1" != -* ]]; then
  CMD="$1"
  shift
fi

case "$CMD" in
  help) usage; exit 0 ;;
  check|plan|apply|guide) ;;
  *) die "unknown command: $CMD (see --help)" ;;
esac

while (( $# )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --dry-run) APPLY_DRY=1 ;;
    --vmid)
      (( $# >= 2 )) && [[ -n "$2" ]] || die "--vmid requires a numeric VM ID"
      VMID="$2"; shift ;;
    --vmid=*)
      VMID="${1#--vmid=}"
      [[ -n "$VMID" ]] || die "--vmid requires a numeric VM ID" ;;
    --mode)
      (( $# >= 2 )) || die "--mode requires auto, host, or guest"
      MODE="$2"; shift ;;
    --mode=*) MODE="${1#--mode=}" ;;
    -*) die "unknown option: $1 (see --help)" ;;
    *)
      [[ -z "$VMID" ]] || die "unexpected extra argument: $1 (see --help)"
      VMID="$1" ;;
  esac
  shift
done

case "$CMD" in
  guide)
    print_nested_kvm_guide both
    printf '\n'
    print_vm_guide
    ;;
  check)
    case "$MODE" in
      auto)
        if [[ -n "$VMID" ]] || is_proxmox_host; then
          check_host "$VMID"
        else
          check_guest
        fi
        ;;
      host)  check_host "$VMID" ;;
      guest)
        [[ -z "$VMID" ]] || warn "--vmid is ignored in guest check mode"
        check_guest
        ;;
      *) die "invalid --mode '$MODE' (expected auto, host, or guest)" ;;
    esac
    ;;
  plan)
    [[ -n "$VMID" ]] || die "plan requires <vmid> (e.g. './proxmox.sh plan 100')"
    cmd_plan "$VMID"
    ;;
  apply)
    [[ -n "$VMID" ]] || die "apply requires <vmid> (e.g. './proxmox.sh apply 100')"
    cmd_apply "$VMID" "$APPLY_DRY"
    ;;
esac
