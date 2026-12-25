#!/usr/bin/env bash
# imessage-box VM control.
#   ./vm.sh start            boot the VM (daemonized qemu; the systemd unit calls this)
#   ./vm.sh stop [SECONDS]   clean shutdown (guest ssh, then ACPI, then quit), default 150 s
#   ./vm.sh restart
#   ./vm.sh ssh [CMD...]     shell in the guest as the box user
#   ./vm.sh shot [NAME]      screenshot to state/shots/NAME.png
#   ./vm.sh vnc [on|off|status]        toggle or show the VNC listener (off by default in steady state)
#   ./vm.sh private-api [on|off|status]  toggle or check BlueBubbles Private API (tapbacks, typing, edits)
#   ./vm.sh apply-config [--dry-run]   apply box.conf (sync systemd unit if installed; restart if running)
#   ./vm.sh compact                    stop the VM, reclaim sparse/zeroed space in disk.qcow2, and restart
#   ./vm.sh reset                      go back to the clean post-install image (signs out of iMessage)
# BOOT_MODE=install|recovery|run (default: state/vm/boot-mode, else run) selects the OpenCore image.
set -euo pipefail
. "$(dirname "$0")/lib/common.sh"

usage() { sed -n '2,13s/^# \{0,1\}//p' "$0"; }
die_usage() { printf '%s %sERROR:%s %s\n' "$(date '+%H:%M:%S')" "$C_R" "$C_0" "$*" >&2; exit 2; }

require_no_args() {
  local sub="$1"; shift
  if (( $# == 1 )) && [[ "$1" == -h || "$1" == --help ]]; then
    usage
    exit 0
  fi
  (( $# == 0 )) || die_usage "unexpected argument for $sub: $1 (usage: ./vm.sh $sub)"
}

vnc_at_start() { [[ "$1" != run || "$VNC_MODE" == always ]]; }

qemu_args() {
  local mode="$1" osk mac oc vnc_arg vcpus vram hdd_opts fast=0 avail_mb
  osk="$(cat "$VMD/osk")"
  mac="$(cat "$SECRETS/smbios-rom-mac")"   # NIC MAC == OpenCore ROM, required for iMessage
  oc="$VMD/opencore-$mode.qcow2"
  if [[ "$mode" != run || "${INSTALLING:-0}" == 1 ]]; then fast=1; fi
  if (( fast )); then
    vcpus="${INSTALL_CPUS:-$CPUS}"
    vram="${INSTALL_RAM_MB:-$RAM_MB}"
    if [[ -z "${INSTALL_RAM_MB:-}" ]] && (( RAM_MB < 4096 )) && [[ -r /proc/meminfo ]]; then
      avail_mb="$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)"
      (( avail_mb >= 4608 )) && vram=4096
    fi
    hdd_opts="id=MacHDD,if=none,file=$VMD/disk.qcow2,format=qcow2,discard=unmap,cache=unsafe"
  else
    vcpus="$CPUS"
    vram="$RAM_MB"
    hdd_opts="id=MacHDD,if=none,file=$VMD/disk.qcow2,format=qcow2,discard=unmap"
  fi
  if vnc_at_start "$mode"; then
    vnc_arg="$BIND_ADDR:$((VNC_PORT - 5900)),password=on"
  else
    vnc_arg="none,password=on"
  fi
  # shellcheck disable=SC2054  # commas belong to qemu option values
  ARGS=(
    -name "$VM_NAME" -daemonize -pidfile "$PIDFILE"
    -enable-kvm -m "$vram"
    -cpu Skylake-Client,-hle,-rtm,kvm=on,vendor=GenuineIntel,+invtsc,vmware-cpuid-freq=on,+ssse3,+sse4.2,+popcnt,+avx,+aes,+xsave,+xsaveopt,check
    -machine q35,vmport=off
    -nodefaults -no-user-config
    -rtc base=utc,clock=host,driftfix=slew
    -smp "$vcpus,cores=$vcpus,sockets=1,threads=1"
    # p2=4,p3=0 (as perf/lightweight-review had it) hangs Ventura's XHCI driver at boot; keep the defaults
    -device qemu-xhci,id=xhci
    -device usb-kbd,bus=xhci.0 -device usb-tablet,bus=xhci.0
    -device "isa-applesmc,osk=$osk"
    -drive "if=pflash,format=raw,readonly=on,file=$VMD/OVMF_CODE_4M.fd"
    -drive "if=pflash,format=raw,file=$VMD/OVMF_VARS.fd"
    -smbios type=2
    -device ich9-ahci,id=sata
    -drive "id=OpenCoreBoot,if=none,snapshot=on,format=qcow2,file=$oc"
    -device ide-hd,bus=sata.2,drive=OpenCoreBoot
    # detect-zeroes=unmap and l2-cache-size=8M (perf/lightweight-review) stall Ventura's boot; keep discard only
    -drive "$hdd_opts"
  )
  if [[ "$DISK_BUS" == nvme ]]; then
    # shellcheck disable=SC2054
    ARGS+=(-device nvme,id=nvme0,serial=imessage-box -device nvme-ns,drive=MacHDD,bus=nvme0)
  else
    # shellcheck disable=SC2054
    ARGS+=(-device ide-hd,bus=sata.4,drive=MacHDD,rotation_rate=1)
  fi
  # shellcheck disable=SC2054
  ARGS+=(
    -netdev "user,id=net0,hostfwd=tcp:$BIND_ADDR:$BB_PORT-:1234,hostfwd=tcp:127.0.0.1:$SSH_PORT-:22"
    -device "virtio-net-pci,netdev=net0,id=net0,mac=$mac"
    -device vmware-svga,vgamem_mb=16
    -display none
    -vnc "$vnc_arg" -k en-us
    -qmp "unix:$QMP_SOCK,server=on,wait=off"
    -qmp "unix:$QMP_TOOL,server=on,wait=off"
    -monitor none
    -serial "file:$VMD/serial.log"
  )
  if [[ "$mode" != run ]]; then
    # shellcheck disable=SC2054
    ARGS+=(-drive "id=InstallMedia,if=none,snapshot=on,format=raw,file=$INSTALLER_IMG"
           -device ide-hd,bus=sata.3,drive=InstallMedia)
  fi
}

# Starting the VM must not race an offline backup or a disk replacement.
# The installer, web console and recovery can already hold install.lock
# when they start the VM, so use the state directory itself for this gate.
lock_disks() {
  exec 8<"$STATE_DIR"
  flock -n 8 || die "another VM startup, backup or disk operation is in progress"
}

lock_operation() {
  umask 077
  [[ -d "$STATE_DIR" ]] || die "no box to manage; run ./install.sh first"
  # The web console hands off the already locked open file description.
  local fd="${BOX_LOCK_FD:-}"
  if [[ "$fd" =~ ^[0-9]+$ && /proc/$$/fd/$fd -ef "$STATE_DIR/install.lock" ]]; then
    exec 9>&"$fd"
    if [[ "$fd" != 9 ]]; then exec {fd}>&-; fi
  else
    exec 9>>"$STATE_DIR/install.lock"
  fi
  flock -n 9 || die "installation or maintenance is in progress"
}

lock_maintenance() {
  lock_operation
  lock_disks
}

_cmd_start() {
  require_no_args start "$@"
  local mode="${BOOT_MODE:-}" pid
  [[ -n "$mode" ]] || mode="$(cat "$VMD/boot-mode" 2>/dev/null || echo run)"
  if pid="$(vm_pid)"; then
    if [[ "$mode" == run ]]; then
      rm -f "$VMD/manual-stopped"
      date -Is > "$VMD/manual-running" 2>/dev/null || true
    fi
    log "$VM_NAME already running (pid $pid)"; return 0
  fi
  [[ -f "$VMD/disk.qcow2" && -f "$VMD/opencore-$mode.qcow2" ]] || die "VM not built yet; run ./install.sh"
  lock_disks
  if vm_running; then return 0; fi
  # A tailnet address may not be up yet at boot.
  local tries=60
  until bind_addr_assigned "$BIND_ADDR"; do
    (( tries-- > 0 )) || die "BIND_ADDR $BIND_ADDR is not on any interface"
    sleep 2
  done
  port_free "$BIND_ADDR" "$BB_PORT" || die "port $BIND_ADDR:$BB_PORT is in use (set BB_PORT in box.conf)"
  if vnc_at_start "$mode"; then
    port_free "$BIND_ADDR" "$VNC_PORT" || die "port $BIND_ADDR:$VNC_PORT is in use (set VNC_PORT in box.conf)"
  fi
  port_free 127.0.0.1 "$SSH_PORT" || die "port 127.0.0.1:$SSH_PORT is in use (set SSH_PORT in box.conf)"
  umask 077
  qemu_args "$mode"
  rm -f "$QMP_SOCK" "$QMP_TOOL" "$PIDFILE"
  if vnc_at_start "$mode"; then
    log "starting $VM_NAME ($mode mode): BlueBubbles $BIND_ADDR:$BB_PORT, VNC $BIND_ADDR:$VNC_PORT"
  else
    log "starting $VM_NAME ($mode mode): BlueBubbles $BIND_ADDR:$BB_PORT, VNC off (./vm.sh vnc on)"
  fi
  local run_nice="$NICE"
  if [[ "$mode" != run || "${INSTALLING:-0}" == 1 ]]; then run_nice=0; fi
  nice -n "$run_nice" qemu-system-x86_64 "${ARGS[@]}" 8>&- 9>&- || return
  if [[ "$mode" == run ]]; then
    rm -f "$VMD/manual-stopped"
    date -Is > "$VMD/manual-running" 2>/dev/null || true
  fi
  for _ in $(seq 1 50); do [[ -S "$QMP_SOCK" ]] && break; sleep 0.2; done
  # VNC refuses every client until a password is set.
  if vnc_at_start "$mode"; then
    boxctl vnc-password "$QMP_SOCK" "$SECRETS/vnc-password" || return
  fi
}

# Keep the failed start output in a known file and on stderr so callers can
# surface it even when systemd swallowed it into the unit journal.
cmd_start() {
  local errfile rc=0 had_e=0
  errfile="$(mktemp "${TMPDIR:-/tmp}/imbox-start.XXXXXX")" || die "could not create temporary file"
  if [[ $- == *e* ]]; then had_e=1; fi
  set +e
  ( set -e; _cmd_start "$@" ) 2>"$errfile"
  rc=$?
  if (( had_e )); then set -e; fi
  cat "$errfile" >&2 || true
  if (( rc == 0 )); then
    rm -f "$VM_START_ERR" 2>/dev/null || true
  elif [[ -s "$errfile" ]]; then
    (umask 077; tail -n 100 "$errfile" > "$VM_START_ERR") 2>/dev/null || true
  else
    rm -f "$VM_START_ERR" 2>/dev/null || true
  fi
  rm -f "$errfile" 2>/dev/null || true
  return "$rc"
}

cmd_stop() {
  local t=150 pid i
  if (( $# == 1 )) && [[ "$1" == -h || "$1" == --help ]]; then
    usage
    exit 0
  fi
  (( $# <= 1 )) || die_usage "unexpected argument for stop: $2 (usage: ./vm.sh stop [SECONDS])"
  if (( $# == 1 )); then
    [[ "$1" =~ ^(0|[1-9][0-9]{0,8})$ ]] || die_usage "invalid timeout for stop: $1 (expected non-negative integer seconds; usage: ./vm.sh stop [SECONDS])"
    t="$1"
  fi
  if [[ -d "$VMD" ]]; then
    rm -f "$VMD/manual-running"
    date -Is > "$VMD/manual-stopped" 2>/dev/null || true
  fi
  pid="$(vm_pid)" || { rm -f "$PIDFILE"; log "$VM_NAME is not running"; return 0; }
  if timeout 15 "${GSSH[@]}" true >/dev/null 2>&1; then
    timeout 20 "${GSSH[@]}" "sudo -n /sbin/shutdown -h now" >/dev/null 2>&1 || true
    log "guest shutdown requested over ssh"
  else
    boxctl powerdown "$QMP_SOCK" 2>/dev/null || true
    log "guest ssh unreachable; sent ACPI power button"
  fi
  for ((i = 0; i < t; i++)); do
    kill -0 "$pid" 2>/dev/null || { rm -f "$PIDFILE"; log "$VM_NAME stopped after ${i}s"; return 0; }
    if (( i == 60 )); then boxctl powerdown "$QMP_SOCK" 2>/dev/null || true; fi
    sleep 1
  done
  warn "still running after ${t}s; forcing quit"
  boxctl quit "$QMP_SOCK" 2>/dev/null || kill "$pid" 2>/dev/null || true
  sleep 3
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" 2>/dev/null || true
    for ((i = 0; i < 25; i++)); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.2
    done
  fi
  if kill -0 "$pid" 2>/dev/null; then
    die "$VM_NAME (pid $pid) is still running after SIGKILL; refusing to remove $PIDFILE"
  fi
  rm -f "$PIDFILE"
  return 0
}

# systemctl only reports a generic unit failure; recover the actual start error
# from the file vm.sh start writes (or the unit journal when start never ran).
_report_restart_error() {
  local since="$1" out=""
  if [[ -s "$VM_START_ERR" ]]; then
    cat "$VM_START_ERR" >&2 || true
    return 0
  fi
  have journalctl || return 0
  out="$(journalctl -q --since "$since" -n 30 --no-pager -o cat -u "$VM_NAME.service" 2>/dev/null || true)"
  if [[ -n "$out" ]]; then
    printf '%s\n' "$out" >&2 || true
  fi
  return 0
}

_restart_systemd_unit() {
  local err_file err="" rc=0
  if [[ $EUID -eq 0 ]]; then
    systemctl restart "$VM_NAME.service" 9>&-
    return
  fi
  err_file="$(mktemp)" || return 1
  LC_ALL=C systemctl --no-ask-password restart "$VM_NAME.service" >/dev/null 2>"$err_file" 9>&- || rc=$?
  err="$(cat "$err_file" 2>/dev/null || true)"
  rm -f "$err_file"
  if (( rc == 0 )); then
    return 0
  fi
  if grep -qiE 'access denied|interactive authentication|authentication|authorization|not permitted|permission denied|polkit' <<<"$err" && have sudo; then
    sudo systemctl restart "$VM_NAME.service" 9>&-
    return
  fi
  if [[ -n "$err" ]]; then
    printf '%s\n' "$err" >&2
  fi
  return "$rc"
}

cmd_restart() {
  require_no_args restart "$@"
  lock_operation
  if have systemctl && {
    systemctl is-active --quiet "$VM_NAME.service" 2>/dev/null \
      || systemctl is-enabled --quiet "$VM_NAME.service" 2>/dev/null
  }; then
    local since rc=0
    since="$(date '+%Y-%m-%d %H:%M:%S')"
    rm -f "$VM_START_ERR" 2>/dev/null || true
    _restart_systemd_unit || rc=$?
    if (( rc != 0 )); then
      _report_restart_error "$since"
      return "$rc"
    fi
  else
    cmd_stop
    cmd_start
  fi
}

cmd_shot() {
  local name
  if (( $# == 1 )) && [[ "$1" == -h || "$1" == --help ]]; then
    usage
    exit 0
  fi
  (( $# <= 1 )) || die_usage "unexpected argument for shot: $2 (usage: ./vm.sh shot [NAME])"
  if (( $# == 1 )); then
    [[ -n "$1" && "$1" != -* && "$1" != */* && "$1" != "." && "$1" != ".." ]] || \
      die_usage "invalid screenshot name: $1 (usage: ./vm.sh shot [NAME])"
    name="$1"
  else
    name="$(date +%H%M%S)"
  fi
  umask 077
  mkdir -p "$SHOTS"
  boxctl shot "$QMP_TOOL" "$SHOTS/$name.png"
}

cmd_vnc() {
  local sub="status" st
  if (( $# == 1 )) && [[ "$1" == -h || "$1" == --help ]]; then
    usage
    exit 0
  fi
  (( $# <= 1 )) || die_usage "unexpected argument for vnc: $2 (usage: ./vm.sh vnc [on|off|status])"
  if (( $# == 1 )); then sub="$1"; fi
  case "$sub" in
    on)
      vm_running || die "$VM_NAME is not running"
      st="$(boxctl vnc-status "$QMP_SOCK" 2>/dev/null || echo off)"
      if [[ "$st" != on\ * ]]; then
        port_free "$BIND_ADDR" "$VNC_PORT" || die "port $BIND_ADDR:$VNC_PORT is in use (set VNC_PORT in box.conf)"
        boxctl vnc-on "$QMP_SOCK" "$BIND_ADDR" "$VNC_PORT" "$SECRETS/vnc-password"
      fi
      echo "VNC: $BIND_ADDR:$VNC_PORT  password file: $SECRETS/vnc-password"
      if [[ "$BIND_ADDR" == 127.0.0.1 ]]; then
        echo "From another machine: ssh -L $VNC_PORT:127.0.0.1:$VNC_PORT $(id -un)@$(hostname), then VNC to localhost:$VNC_PORT"
      fi
      echo "Turn it back off when done: ./vm.sh vnc off"
      ;;
    off)
      vm_running || die "$VM_NAME is not running"
      boxctl vnc-off "$QMP_SOCK"
      ok "VNC listener disabled"
      ;;
    status)
      if vm_running; then
        st="$(boxctl vnc-status "$QMP_SOCK" 2>/dev/null || echo unknown)"
        if [[ "$st" == on\ * ]]; then
          echo "VNC: $st  password file: $SECRETS/vnc-password (disable with: ./vm.sh vnc off)"
          if [[ "$BIND_ADDR" == 127.0.0.1 ]]; then
            echo "From another machine: ssh -L $VNC_PORT:127.0.0.1:$VNC_PORT $(id -un)@$(hostname), then VNC to localhost:$VNC_PORT"
          fi
        else
          echo "VNC: off (enable with: ./vm.sh vnc on; password file: $SECRETS/vnc-password)"
        fi
      else
        echo "VNC: $BIND_ADDR:$VNC_PORT (VM not running)  password file: $SECRETS/vnc-password"
      fi
      ;;
    *) die_usage "usage: ./vm.sh vnc [on|off|status]" ;;
  esac
}

_COMPACT_SVC=0
_COMPACT_WAS_RUNNING=0
_COMPACT_STOPPED=0
_COMPACT_SUDO=sudo

_compact_cleanup() {
  local rc=$?
  rm -f "$VMD/disk.compact.qcow2"
  exec 8>&-
  if (( _COMPACT_STOPPED )); then
    _COMPACT_STOPPED=0
    if (( rc != 0 )); then
      warn "compact aborted (exit $rc); restarting $VM_NAME"
    fi
    if (( _COMPACT_SVC )); then
      $_COMPACT_SUDO systemctl start "$VM_NAME.service" || warn "failed to restart $VM_NAME.service"
    elif (( _COMPACT_WAS_RUNNING )); then
      cmd_start || warn "failed to restart $VM_NAME"
    fi
  fi
}

cmd_compact() {
  require_no_args compact "$@"
  [[ -f "$VMD/disk.qcow2" ]] || die "no disk image at $VMD/disk.qcow2"
  lock_maintenance
  local before after backing free_gb need_gb
  _COMPACT_SVC=0
  _COMPACT_WAS_RUNNING=0
  _COMPACT_STOPPED=0
  _COMPACT_SUDO=sudo
  [[ $EUID -eq 0 ]] && _COMPACT_SUDO=""
  free_gb=$(( $(df -P -k "$VMD" | awk 'NR==2{print $4}') / 1024 / 1024 ))
  need_gb=$(( ($(du -k "$VMD/disk.qcow2" | cut -f1) + 1048575) / 1048576 + 1 ))
  (( free_gb >= need_gb )) || die "only ${free_gb} GB free under $VMD; compact needs at least ${need_gb} GB free"
  trap _compact_cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if systemctl is-active --quiet "$VM_NAME.service" 2>/dev/null; then
    _COMPACT_SVC=1; _COMPACT_WAS_RUNNING=1
    $_COMPACT_SUDO systemctl stop "$VM_NAME.service"
    _COMPACT_STOPPED=1
  elif vm_running; then
    _COMPACT_WAS_RUNNING=1
    _COMPACT_STOPPED=1
  fi
  cmd_stop
  before="$(du -h "$VMD/disk.qcow2" | cut -f1)"
  backing="$(qemu-img info --output=json "$VMD/disk.qcow2" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("backing-filename",""))')"
  log "compacting $VMD/disk.qcow2 (currently $before)..."
  (
    trap 'rm -f "$VMD/disk.compact.qcow2"' EXIT
    cd "$VMD"
    rm -f disk.compact.qcow2
    if [[ -n "$backing" ]]; then
      qemu-img convert -f qcow2 -O qcow2 -B "$backing" -F qcow2 disk.qcow2 disk.compact.qcow2
    else
      qemu-img convert -f qcow2 -O qcow2 disk.qcow2 disk.compact.qcow2
    fi
    qemu-img check -q disk.compact.qcow2
    mv -f disk.compact.qcow2 disk.qcow2
  )
  after="$(du -h "$VMD/disk.qcow2" | cut -f1)"
  ok "compacted disk.qcow2: $before -> $after"
  _COMPACT_STOPPED=0
  trap - EXIT INT TERM
  exec 8>&-
  if (( _COMPACT_SVC )); then $_COMPACT_SUDO systemctl start "$VM_NAME.service"
  elif (( _COMPACT_WAS_RUNNING )); then cmd_start; fi
}

cmd_reset() {
  require_no_args reset "$@"
  [[ -f "$VMD/base.qcow2" ]] || die "no clean base image (SNAPSHOT=0 or install not finished)"
  lock_maintenance
  [[ -s "$VMD/OVMF_VARS.base.fd" ]] || die "missing base NVRAM; refusing to replace the disk"
  local svc=0 was_running=0
  if have systemctl && systemctl is-active --quiet "$VM_NAME.service" 2>/dev/null; then
    svc=1; was_running=1
    _as_root systemctl stop "$VM_NAME.service" 9>&-
  elif vm_running; then
    was_running=1
  fi
  cmd_stop
  (
    trap 'rm -f "$VMD/disk.qcow2.new"' EXIT
    cd "$VMD"
    qemu-img create -q -f qcow2 -b base.qcow2 -F qcow2 disk.qcow2.new
    mv -f disk.qcow2.new disk.qcow2
  )
  cp "$VMD/OVMF_VARS.base.fd" "$VMD/OVMF_VARS.fd"
  exec 8>&-
  ok "disk reset to the clean post-install image"
  if (( svc )); then
    _as_root systemctl start "$VM_NAME.service" 9>&-
  elif (( was_running )); then
    cmd_start
  fi
}

cmd_apply_config() {
  local dry=0 unit="/etc/systemd/system/$VM_NAME.service" body has_systemd=0 svc_active=0
  case "${1:-}" in
    "")
      (( $# == 0 )) || die_usage "unexpected argument for apply-config: $1 (usage: ./vm.sh apply-config [--dry-run])"
      ;;
    -h|--help)
      (( $# == 1 )) || die_usage "unexpected argument for apply-config: $2 (usage: ./vm.sh apply-config [--dry-run])"
      usage
      exit 0
      ;;
    --dry-run)
      (( $# == 1 )) || die_usage "unexpected argument for apply-config: $2 (usage: ./vm.sh apply-config [--dry-run])"
      dry=1
      ;;
    *)
      die_usage "unknown option for apply-config: $1 (usage: ./vm.sh apply-config [--dry-run])"
      ;;
  esac
  refuse_root "./vm.sh apply-config"
  validate_unit_config || die "invalid systemd unit/cgroup configuration in $BOX_CONF"
  if (( dry )); then
    body="$(render_systemd_unit)"
    printf '[dry-run] would write %s:\n%s\n' "$unit" "$body"
    return 0
  fi
  if have systemctl && [[ -d /run/systemd/system ]]; then
    has_systemd=1
  fi
  lock_operation
  if vm_running; then
    if have ip && ! bind_addr_assigned "$BIND_ADDR"; then
      die "BIND_ADDR $BIND_ADDR is not on any local interface (check 'ip -br addr' or update BIND_ADDR in $BOX_CONF)"
    fi
    if have ss; then
      local cur_bb_addr="" cur_bb_port="" cur_ssh_port="" cur_vnc_addr="" cur_vnc_port=""
      if read -r cur_bb_addr cur_bb_port cur_ssh_port cur_vnc_addr cur_vnc_port < <(vm_runtime_ports); then
        local ignore_bb="" ignore_ssh="" ignore_vnc=""
        if [[ "$BB_PORT" == "$cur_bb_port" && "$cur_bb_addr" != "-" ]]; then ignore_bb="$cur_bb_addr"; fi
        if [[ "$SSH_PORT" == "$cur_ssh_port" ]]; then ignore_ssh="127.0.0.1"; fi
        if [[ "$VNC_PORT" == "$cur_vnc_port" && "$cur_vnc_addr" != "-" ]]; then ignore_vnc="$cur_vnc_addr"; fi
        port_free "$BIND_ADDR" "$BB_PORT" "$ignore_bb" || die "port $BIND_ADDR:$BB_PORT is already in use (set BB_PORT in $BOX_CONF)"
        port_free 127.0.0.1 "$SSH_PORT" "$ignore_ssh" || die "port 127.0.0.1:$SSH_PORT is already in use (set SSH_PORT in $BOX_CONF)"
        if [[ "$VNC_MODE" == always ]]; then
          port_free "$BIND_ADDR" "$VNC_PORT" "$ignore_vnc" || die "port $BIND_ADDR:$VNC_PORT is already in use (set VNC_PORT in $BOX_CONF)"
        fi
      fi
    fi
  fi
  if (( has_systemd )) && [[ -e "$unit" ]]; then
    apply_systemd_unit apply
  elif [[ -e "$unit" ]]; then
    warn "systemd is not running; skipping $unit update"
  fi
  if (( has_systemd )) && systemctl is-active --quiet "$VM_NAME.service" 2>/dev/null; then
    svc_active=1
  fi
  if vm_running && (( ! svc_active )); then
    if ! vm_runtime_matches; then
      if (( has_systemd )) && [[ -e "$unit" ]]; then
        log "restarting $VM_NAME (running outside systemd) to apply updated configuration"
      else
        log "restarting $VM_NAME to apply updated configuration"
      fi
      cmd_stop
      cmd_start
    fi
  fi
  if vm_running; then
    if ! vm_runtime_matches; then
      die "running $VM_NAME does not match $BOX_CONF; refusing to update BlueBubbles server_address in guest"
    fi
    sync_guest_server_address || die "updated host config, but failed to sync BlueBubbles server_address in guest"
  elif (( ! has_systemd )) || [[ ! -e "$unit" ]]; then
    ok "validated $BOX_CONF; changes will take effect on next ./vm.sh start"
  fi
}

private_api_state() {
  local info
  info="$(bb_api server/info 2>/dev/null || true)"
  [[ -n "$info" ]] || { echo unreachable; return 0; }
  python3 - "$info" <<'EOF'
import json, sys
try:
    payload = json.loads(sys.argv[1])
except json.JSONDecodeError:
    print("unreachable")
    sys.exit(0)
d = payload.get("data") if isinstance(payload, dict) else None
if not isinstance(d, dict):
    print("unreachable")
    sys.exit(0)
if d.get("private_api"):
    print("on_connected" if d.get("helper_connected") else "on_disconnected")
else:
    print("off")
EOF
}

cmd_private_api() {
  local sub="status" i state
  if (( $# == 1 )) && [[ "$1" == -h || "$1" == --help ]]; then
    usage
    exit 0
  fi
  (( $# <= 1 )) || die_usage "unexpected argument for private-api: $2 (usage: ./vm.sh private-api [on|off|status])"
  if (( $# == 1 )); then sub="$1"; fi
  case "$sub" in
    status|on|off) ;;
    *) die_usage "usage: ./vm.sh private-api [on|off|status]" ;;
  esac
  vm_running || die "$VM_NAME is not running"
  bb_api ping 2>/dev/null | grep -q pong || die "BlueBubbles is not answering on $(local_addr):$BB_PORT"
  case "$sub" in
    status)
      case "$(private_api_state)" in
        on_connected)    echo "Private API: on (helper connected)" ;;
        on_disconnected) echo "Private API: on (helper disconnected)" ;;
        off)             echo "Private API: off (enable with: ./vm.sh private-api on)" ;;
        *)
          echo "Private API: unknown (server/info unavailable)"
          return 1
          ;;
      esac
      ;;
    on)
      guest_ssh 'csrutil status 2>/dev/null | grep -q disabled' || die "SIP is enabled in the guest; Private API requires SIP=off"
      [[ -r "$SECRETS/mac-user-password" ]] || die "missing $SECRETS/mac-user-password"
      log "disabling macOS library validation inside the guest"
      { cat "$SECRETS/mac-user-password"; echo; } | guest_ssh 'sudo -S -p "" defaults write /Library/Preferences/com.apple.security.libraryvalidation.plist DisableLibraryValidation -bool true' >/dev/null
      log "enabling BlueBubbles Private API (process-dylib) and restarting BlueBubbles"
      if ! guest_ssh bash -s <<'EOF'
set -euo pipefail
DB="$HOME/Library/Application Support/bluebubbles-server/config.db"
osascript -e 'quit app "BlueBubbles"' >/dev/null 2>&1 || true
sleep 3
pkill -f BlueBubbles.app 2>/dev/null || true
sleep 2
sqlite3 "$DB" "update config set value='1' where name='enable_private_api'; update config set value='process-dylib' where name='private_api_mode';"
open -g -a /Applications/BlueBubbles.app
EOF
      then
        die "failed to enable Private API in the guest; run ./doctor.sh or inspect BlueBubbles over ./vm.sh ssh"
      fi
      state="unreachable"
      for ((i = 0; i < 15; i++)); do
        sleep 2
        state="$(private_api_state)"
        if [[ "$state" == on_connected ]]; then break; fi
      done
      case "$state" in
        on_connected)
          ok "Private API enabled and helper connected"
          ;;
        on_disconnected)
          die "Private API is enabled in config, but the helper did not connect; run ./doctor.sh or ./status.sh, or disable it with ./vm.sh private-api off"
          ;;
        off)
          die "BlueBubbles restarted with Private API still off; run ./doctor.sh or inspect BlueBubbles over ./vm.sh ssh"
          ;;
        *)
          die "BlueBubbles is not answering on $(local_addr):$BB_PORT after enabling Private API; run ./doctor.sh, inspect BlueBubbles over ./vm.sh ssh, or restart the VM (./vm.sh restart)"
          ;;
      esac
      ;;
    off)
      log "disabling BlueBubbles Private API and restarting BlueBubbles"
      if ! guest_ssh bash -s <<'EOF'
set -euo pipefail
DB="$HOME/Library/Application Support/bluebubbles-server/config.db"
osascript -e 'quit app "BlueBubbles"' >/dev/null 2>&1 || true
sleep 3
pkill -f BlueBubbles.app 2>/dev/null || true
sleep 2
sqlite3 "$DB" "update config set value='0' where name='enable_private_api';"
open -g -a /Applications/BlueBubbles.app
EOF
      then
        die "failed to disable Private API in the guest; run ./doctor.sh or inspect BlueBubbles over ./vm.sh ssh"
      fi
      state="unreachable"
      for ((i = 0; i < 15; i++)); do
        sleep 2
        if bb_api ping 2>/dev/null | grep -q pong; then
          state="$(private_api_state)"
          if [[ "$state" == off ]]; then break; fi
        else
          state="unreachable"
        fi
      done
      case "$state" in
        off)
          ok "Private API disabled"
          ;;
        on_connected|on_disconnected)
          die "BlueBubbles restarted with Private API still on; run ./doctor.sh or inspect BlueBubbles over ./vm.sh ssh"
          ;;
        *)
          die "BlueBubbles did not come back on $(local_addr):$BB_PORT after disabling Private API; run ./doctor.sh, inspect BlueBubbles over ./vm.sh ssh, or restart the VM (./vm.sh restart)"
          ;;
      esac
      ;;
  esac
}

case "${1:-}" in
  -h|--help)
    (( $# == 1 )) || die_usage "unexpected argument: $2"
    usage
    exit 0
    ;;
  start) shift; cmd_start "$@" ;;
  stop) shift; cmd_stop "$@" ;;
  restart) shift; cmd_restart "$@" ;;
  ssh) shift; guest_ssh "$@" ;;
  shot) shift; cmd_shot "$@" ;;
  vnc) shift; cmd_vnc "$@" ;;
  private-api) shift; cmd_private_api "$@" ;;
  apply-config) shift; cmd_apply_config "$@" ;;
  compact) shift; cmd_compact "$@" ;;
  reset) shift; cmd_reset "$@" ;;
  "") usage >&2; exit 2 ;;
  *) die_usage "unknown command: $1 (see --help)" ;;
esac
