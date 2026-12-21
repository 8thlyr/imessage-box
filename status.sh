#!/usr/bin/env bash
# Is the box working? VM, BlueBubbles API and the iMessage account it detects.
#   ./status.sh          full status (includes a 0.5 s live CPU sample)
#   ./status.sh --fast   skip live CPU sampling and report ps average CPU (for health polling)
# Exit status: 0 all good, 1 VM or BlueBubbles down, 2 up but not signed in to iMessage.
set -uo pipefail
. "$(dirname "$0")/lib/common.sh"

FAST=0
for a in "$@"; do
  case "$a" in
    --fast) FAST=1 ;;
    -h|--help) sed -n '2,5p' "$0"; exit 0 ;;
    *) die "unknown option: $a (see --help)" ;;
  esac
done

rc=0
if pid="$(vm_pid)" && read -r etime rss_kb pcpu < <(LC_ALL=C ps -o etime=,rss=,%cpu= -p "$pid"); then
  cpu_note=" ps avg"
  if (( ! FAST )); then
    live_cpu="$(python3 - "$pid" "${STATUS_CPU_SAMPLE_S:-0.5}" <<'EOF' 2>/dev/null || true
import os, sys, time
pid, dt = sys.argv[1], float(sys.argv[2])
def ticks():
    with open(f"/proc/{pid}/stat") as f:
        rest = f.read().rsplit(")", 1)[1].split()
    return int(rest[11]) + int(rest[12])
clk = os.sysconf("SC_CLK_TCK")
t0, c0 = time.monotonic(), ticks()
time.sleep(dt)
t1, c1 = time.monotonic(), ticks()
print(f"{max(0.0, (c1 - c0) / clk / max(t1 - t0, 1e-6) * 100.0):.1f}")
EOF
)"
    if [[ -n "$live_cpu" ]]; then
      pcpu="$live_cpu"
      cpu_note=""
    fi
  fi
  printf 'VM           running (%s, pid %s, up %s, RSS %s MB, CPU %s%%%s)\n' \
    "$VM_NAME" "$pid" "$etime" "$((rss_kb / 1024))" "$pcpu" "$cpu_note"
else
  printf 'VM           not running\n'; rc=1
fi
if [[ -f "$VMD/disk.qcow2" ]]; then
  disk_sz="$(du -h "$VMD/disk.qcow2" | cut -f1)"
  if [[ -f "$VMD/base.qcow2" ]]; then
    base_sz="$(du -h "$VMD/base.qcow2" | cut -f1)"
    printf 'disk         overlay %s + base %s\n' "$disk_sz" "$base_sz"
  else
    printf 'disk         %s\n' "$disk_sz"
  fi
fi
if systemctl cat "$VM_NAME.service" >/dev/null 2>&1; then
  printf 'service      %s.service %s, %s\n' "$VM_NAME" "$(systemctl is-enabled "$VM_NAME.service" 2>/dev/null)" "$(systemctl is-active "$VM_NAME.service" 2>/dev/null)"
fi

if [[ ! -f "$SECRETS/bluebubbles-password" ]]; then
  printf 'BlueBubbles  not installed yet (run ./install.sh)\n'; exit 1
fi
if bb_api ping 2>/dev/null | grep -q pong; then
  info="$(bb_api server/info 2>/dev/null || true)"
  python3 - "$info" <<'EOF'
import json, sys
raw = sys.argv[1]
try:
    payload = json.loads(raw) if raw.strip() else None
except json.JSONDecodeError:
    payload = None
d = payload.get("data") if isinstance(payload, dict) else None
if not isinstance(d, dict):
    print("BlueBubbles  up (server/info unavailable)")
    print("iMessage     unknown (server/info unavailable)")
    sys.exit(1)
if d.get("private_api"):
    papi = "on (helper connected)" if d.get("helper_connected") else "on (helper disconnected)"
else:
    papi = "off"
print("BlueBubbles  up (server %s on macOS %s, proxy %s, private API %s)" % (
    d.get("server_version"), d.get("os_version"), d.get("proxy_service"), papi))
acct = d.get("detected_imessage")
print("iMessage     " + ("signed in as %s" % acct if acct else "not signed in (run ./signin.sh)"))
sys.exit(0 if acct else 2)
EOF
  r=$?; (( rc == 0 )) && rc=$r
else
  printf 'BlueBubbles  not answering on %s:%s\n' "$(local_addr)" "$BB_PORT"; rc=1
fi

printf 'client URL   %s (password: %s)\n' "$(server_url)" "$SECRETS/bluebubbles-password"
if vm_running; then
  if [[ -S "$QMP_SOCK" ]]; then
    vnc_st="$(boxctl vnc-status "$QMP_SOCK" 2>/dev/null || echo unknown)"
  else
    vnc_st="unknown"
  fi
  if [[ "$vnc_st" == on\ * ]]; then
    printf 'VNC          %s (password: %s; disable with ./vm.sh vnc off)\n' "$vnc_st" "$SECRETS/vnc-password"
  else
    printf 'VNC          off (enable with ./vm.sh vnc on)\n'
  fi
else
  printf 'VNC          %s:%s (mode: %s, password: %s)\n' "$BIND_ADDR" "$VNC_PORT" "$VNC_MODE" "$SECRETS/vnc-password"
fi
exit "$rc"
