<div align="center">

# imessage-box

**Full iMessage on a leftover Linux box. One script. No Mac mini.**

[![License: MIT](https://img.shields.io/badge/license-MIT-111827?style=flat-square)](LICENSE)
[![macOS 13 Ventura](https://img.shields.io/badge/guest-macOS%2013%20Ventura-111827?style=flat-square)](#requirements)
[![BlueBubbles 1.9.12 + Private API](https://img.shields.io/badge/BlueBubbles-1.9.12%20%2B%20Private%20API-0284c7?style=flat-square)](#connect-a-client-or-send-your-first-message)
[![Idle CPU 3-6%](https://img.shields.io/badge/idle%20CPU-3--6%25%20of%201%20core-16a34a?style=flat-square)](#before-vs-after)
[![Host RAM ~2 GB](https://img.shields.io/badge/host%20RAM-~2.0%20GB%20RSS-16a34a?style=flat-square)](#before-vs-after)
[![Disk 11 GB NVMe](https://img.shields.io/badge/disk-11%20GB%20zstd%20NVMe-16a34a?style=flat-square)](#before-vs-after)
[![Tested: Arch Intel & Ubuntu AMD](https://img.shields.io/badge/tested-Arch%20Intel%20%7C%20Ubuntu%20AMD-334155?style=flat-square)](REPORT.md)

[Quickstart](#quickstart) · [Manage your box](#manage-your-box) · [Commands](#commands) · [Requirements](#requirements) · [Compatibility](compatibility/)

</div>

---

`imessage-box` turns an old Intel NUC, OptiPlex, ThinkPad or homelab Linux server into a headless
macOS 13 (Ventura) KVM virtual machine running [BlueBubbles](https://bluebubbles.app) with Private
API enabled out of the box. You get real blue bubbles on Android, Linux, Windows and web, plus a
clean HTTP and WebSocket API for scripts, home automation and AI agents, without dedicating a Mac
or burning half your server to keep macOS alive.

```text
$ ./status.sh
VM           running (imessage-box, pid 1023373, up 03:05:27, RSS 2068 MB, CPU 3.0%)
disk         overlay 584M + base 11G
service      imessage-box.service enabled, active
BlueBubbles  up (server 1.9.12 on macOS 13.7.8, proxy dynamic-dns, private API on (helper connected))
iMessage     signed in as you@example.com
client URL   http://100.x.y.z:1234 (password: .../state/secrets/bluebubbles-password)
VNC          off (enable with ./vm.sh vnc on)
```

> **Unofficial.** Not affiliated with, endorsed by or supported by Apple Inc. or BlueBubbles. macOS
> and iMessage belong to Apple. Apple's macOS EULA only permits running macOS on Apple-branded
> hardware. See [Licensing and terms](#licensing-and-terms).

## Quickstart

Four commands from bare Linux to full iMessage (tapbacks, inline replies, typing indicators, edits,
unsends, attachments, group chats, REST API and WebSockets):

```sh
git clone https://github.com/8thlyr/imessage-box.git && cd imessage-box
./install.sh --check                  # read-only check for KVM, AVX2, RAM and disk
./install.sh --lean --bind tailscale  # 3 GB lean profile on your Tailscale IP (~35-42 min unattended)
./signin.sh                           # enter your Apple ID and the 6-digit code from your iPhone
```

- Running on Proxmox VE? [Set up nested KVM](docs/proxmox.md) in a Debian or Ubuntu VM first.
- Not sure your hardware will work? [Check the compatibility reports](compatibility/).
- Want a 4 GB VM bound only to `127.0.0.1`? Run plain `./install.sh` with no flags.
- Not on Tailscale? Pass `--bind lan` (auto-detects your LAN IPv4), `--bind loopback`, or
  `--bind <ip>`.
- Want to verify your host boots macOS Recovery before committing 40 minutes? Run
  `./install.sh --smoke-test` (~2 minutes after downloads; installs host packages, tunes KVM,
  downloads the macOS Recovery image and builds VM images and secrets, then boots Recovery on a
  temporary disk). It refuses to run if `state/vm/disk.qcow2` or `state/vm/base.qcow2` already
  exists.

`install.sh` downloads macOS straight from Apple, installs it unattended, skips Setup Assistant,
strips out non-iMessage macOS bloat, installs and configures BlueBubbles with Private API active,
compresses the clean disk into a read-only zstd base image, and installs a boot-time systemd unit.
Every phase is idempotent and resumable.

## Connect a client or send your first message

On a phone, open the QR scanner in BlueBubbles setup and run `./pair.sh` in a private terminal
on the host. Install `qrencode` first. The phone must be able to reach the box. Use
`./pair.sh --url https://your-box.example` to specify a different reachable address.
**The code contains the server password.** Keep it out of screenshots, recordings and
shared terminals. If you use `--output pairing.png`, delete the file after scanning.

For manual setup, grab your URL and generated 32-character password:

```sh
./status.sh
cat state/secrets/bluebubbles-password
```

- **Android, desktop or web:** Install any [BlueBubbles client](https://bluebubbles.app/downloads),
  point it at the `client URL` above, paste the password, and toggle on **Private API Features** in
  the client settings.
- **Omarchy desktop bar widget:** [8thlyr/omarchy-imessage](https://github.com/8thlyr/omarchy-imessage)
  adds a bar icon, dropdown inbox, inline images, desktop notifications, and quick replies straight
  to `omarchy-shell`. Pair it with a local checkout in one command:

```sh
git clone https://github.com/8thlyr/omarchy-imessage.git && cd omarchy-imessage
./install.sh --from-imessage-box /path/to/imessage-box --put --restart
./install.sh --check
```

- **Bash, cron or AI agents:**

```sh
BB_URL="http://127.0.0.1:1234"   # or the client URL from ./status.sh
BB_PW="$(cat state/secrets/bluebubbles-password)"

# Check server health and Private API helper status
curl -fsS -G "$BB_URL/api/v1/server/info" --data-urlencode "password=$BB_PW"

# Send an iMessage to an existing chat GUID (list chats via POST /api/v1/chat/query)
curl -fsS -X POST "$BB_URL/api/v1/message/text?password=$BB_PW" \
  -H 'Content-Type: application/json' \
  -d '{"chatGuid":"iMessage;-;+15551234567","message":"Hello from Linux","tempGuid":"test-1"}'
```

Full REST and webhook docs:
<https://docs.bluebubbles.app/server/developer-guides/rest-api-and-webhooks>.

## Before vs. after

Stock macOS-in-KVM tutorials leave you with a 40+ GB disk, an always-open VNC port and two CPU
cores pinned at 100% forever. Here is what `imessage-box` changes, verified live across Arch Linux
(Intel i5-10400, signed in) and Ubuntu 24.04 (AMD EPYC, NVMe default):

| Dimension | Typical macOS KVM VM | `imessage-box` (`--lean`) |
|---|---|---|
| Idle host CPU | 150-200% (headless audio/AirPlay spin) | **3-6% of one core** (3.0% measured after 2h uptime) |
| Host RAM (RSS) | 4-8 GB uncapped | **~2.0-2.1 GB resident** (3 GB guest; capped at 4 GB max) |
| Disk on host | 27-45 GB raw (grows forever on SATA) | **11 GB zstd base + thin overlay** (native NVMe TRIM) |
| Install peak disk | ~45-60 GB | **~32 GB** (zstd base compresses in **43 s**) |
| VNC exposure | Listening 24/7 | **Off at rest** (`-vnc none`; on-demand via QMP) |
| Private API | MacForge + manual Recovery/SIP clicks | **Automatic** (`BlueBubblesHelper.dylib`, zero clicks) |
| First boot + snapshot | 10 min 32 s | **2 min 46 s** |
| Host protection | None | systemd `MemoryMax`, `CPUQuota`, `IOWeight`, `OOMScoreAdjust` |

Full test logs and run-by-run timings live in [REPORT.md](REPORT.md).

## Architecture

```text
  Android / Web / Desktop / curl / AI Agent
                     |
           Tailscale / LAN / 127.0.0.1 :1234   (no Cloudflare or ngrok tunnels)
                     |
  +------------------v-------------------------------------------------------+
  | systemd unit: imessage-box.service (--lean; 4 GB default: 4.5G/5G/170%)  |
  | MemoryHigh=3.5G | MemoryMax=4G | CPUQuota=150% | Nice=10 | OOMScore=200  |
  |                                                                          |
  |  +--------------------------------------------------------------------+  |
  |  | Headless QEMU/KVM (-display none -vnc none, 16 MiB VRAM)           |  |
  |  | QMP sockets: on-demand VNC (display-update), screenshots, typing   |  |
  |  |                                                                    |  |
  |  |  +--------------------------------------------------------------+  |  |
  |  |  | Trimmed macOS 13.7.8 (Ventura) on QEMU NVMe (TRIM: Yes)      |  |  |
  |  |  |  OFF: Spotlight, Time Machine, Siri, Photos ML, animations,  |  |  |
  |  |  |       AirPlayXPCHelper, coreaudiod, ContextStore, AirPlayUI  |  |  |
  |  |  |  ON:  imagent, apsd, identityservicesd, Messages.app         |  |  |
  |  |  |       BlueBubbles 1.9.12 + Private API (process-dylib)       |  |  |
  |  |  |       60s self-healing keepalive LaunchAgent                 |  |  |
  |  |  +--------------------------------------------------------------+  |  |
  |  |         |                                             |            |  |
  |  |   base.qcow2 (11 GB zstd, ro)                   disk.qcow2 (rw)    |  |
  |  +--------------------------------------------------------------------+  |
  +--------------------------------------------------------------------------+
                     |
                Apple iMessage
```

## How it stays small and quiet

1. **No headless CPU spin.** On a VM with no audio hardware, macOS's `AirPlayXPCHelper`,
   `coreaudiod`, `ContextStoreAgent` and `AirPlayUIAgent` busy-loop at 150-200% CPU. First boot
   disables those plus Spotlight, Time Machine, Siri, Photos ML (`photoanalysisd`,
   `mediaanalysisd`), telemetry and software-rendered WindowServer animations, while leaving every
   messaging daemon (`imagent`, `imtransferagent`, `identityservicesd`, `apsd`, `accountsd`, `akd`,
   `securityd`, `tccd`) untouched.
2. **Native NVMe TRIM + read-only zstd base.** The guest uses QEMU's emulated NVMe controller
   (`DISK_BUS=nvme`), so macOS's `IONVMeFamily` enables native TRIM (`TRIM Support: Yes`). Deleted
   installer payloads and attachments free real host blocks, shrinking the base disk from 27 GB to
   15 GB before 16-coroutine zstd compresses it in ~43 s into an **11 GB** read-only `base.qcow2`
   under a thin writable overlay.
3. **Zero VNC attack surface at rest.** Steady state runs with `-display none -vnc none`,
   `-nodefaults`, `-machine q35,vmport=off`, and 16 MiB virtual VRAM. QMP `screendump` and keyboard
   injection still work for `./signin.sh` and `./vm.sh shot`, and `./vm.sh vnc on` opens VNC
   dynamically via QMP `display-update`.
4. **Fast install, lean runtime.** During install, Recovery and first boot, QEMU automatically
   boosts vCPUs (`INSTALL_CPUS`, power-of-2 up to 8), runs at `nice 0`, and uses `cache=unsafe` on
   the disposable installer disk. Once finished, it drops back to `CPUS=2`, `Nice=10` and normal
   crash-safe disk caching inside a systemd cgroup cage.
5. **Native Private API, zero MacForge.** With `SIP=off` (default), first boot grants BlueBubbles'
   TCC permissions automatically, sets `DisableLibraryValidation=true`, and enables BlueBubbles
   1.9.12's bundled `BlueBubblesHelper.dylib` (`process-dylib` mode). A 60-second guest LaunchAgent
   relaunches BlueBubbles if two local pings fail.

## Requirements

| Requirement | Minimum |
|---|---|
| **CPU** | x86_64 with VT-x or AMD-V, and AVX2 (Intel Haswell 2013+ or AMD Ryzen/EPYC; ARM / Raspberry Pi will not work). Tested end to end on both Intel and AMD. |
| **KVM** | `/dev/kvm`. Cloud VMs need nested virtualization (GCP `--enable-nested-virtualization`, Azure Dv3/Ev3+, Proxmox `cpu: host`, or bare metal). |
| **RAM** | **3.5 GB free** for `--lean` (fits comfortably on a 6-8 GB box) or **4.5 GB free** for the 4 GB default. |
| **Disk** | **~32 GB free** during install (plus ~2 GB download cache); settles to **~11 GB** base + thin overlay (`DISK_BUS=sata` legacy fallback uses ~45 GB peak / ~21 GB final). |
| **Distro** | Arch and Ubuntu (both tested end to end), Debian and Fedora (openSUSE best effort). RHEL/CentOS `qemu-kvm` strips `isa-applesmc` and will not work. |
| **Network** | Outbound HTTPS to Apple (macOS install, iMessage) and GitHub (OSX-KVM, OpenCore, BlueBubbles), plus plain HTTP on port 80 to `osrecovery.apple.com` (macOS recovery download via OSX-KVM's `fetch-macOS-v2.py`). |

## Manage your box

Run `./doctor.sh` if installation stalls, the guest stops responding, or messages stop
syncing. It checks the box without changing it. For monitoring, use `./status.sh --json --fast`.
Check the exit code as well as the JSON: `0` means ready, `1` means unavailable and `2` means
BlueBubbles is up but Messages isn't signed in.

Run `./web.sh` for the management console. Open the private link it prints. You can inspect
VM and BlueBubbles health, review guest events, capture the guest screen, restart the VM
and edit CPU, RAM and scheduling settings. Screenshots can show private messages.

The console listens only on the host's loopback interface. For a remote box, forward the
port from your computer with `ssh -N -L 8768:127.0.0.1:8768 user@box`, then open the
printed link on that computer. Treat the link like a password. Stop the console with Ctrl+C.

Saving configuration changes `box.conf`. Run `./vm.sh apply-config` on the host to apply
the updated settings (syncing the systemd unit when installed, restarting a running VM, and
updating BlueBubbles' advertised URL). If the console can't request a service restart without
a password, configure polkit/sudoers (`./recover.sh privilege`) or restart from the terminal.
A restart waits for a slow guest shutdown and startup to finish, and reports the underlying
reason if it fails (such as a port already in use or another startup or backup running).

### Automatic recovery

The guest already tries to relaunch BlueBubbles. For a second line of defense on the host,
run `./recover.sh check --dry-run`, then `./recover.sh watch` in the foreground or
`./recover.sh enable` to install a user systemd timer. Nothing is enabled automatically.
Use `./recover.sh status` to inspect it and `./recover.sh disable` to remove the timer.
Headless user timers may need `sudo loginctl enable-linger "$USER"`.

The host waits for at least three failed checks over 150 seconds before acting. It probes
BlueBubbles over guest SSH before deciding whether to restart the app or the VM. It leaves
intentionally stopped VMs (`systemctl stop` or `./vm.sh stop`) alone, recovers crashed or
rebooted `--no-service` VMs automatically, and won't restart on iMessage sign-out or a full
host or guest disk (reporting the fault with recovery steps instead). By default it
waits five minutes between attempts and allows three attempts per hour, including failed
ones, and `./recover.sh status` shows the last error and active disk or sign-out faults. If recovery stopped a manual
VM but couldn't restart it, the next eligible check will retry (`./recover.sh reset` cancels
that retry). For a systemd-managed VM, `./recover.sh enable` warns if non-interactive
restarts aren't configured yet; see `./recover.sh privilege` for permissions scoped to
restarting this one service. A manual VM doesn't need that permission.

### Back up or move a box

Install `age` and `qemu-img` on both hosts. Stop the service first, or use `./vm.sh stop`
for a manual VM. Keep your encryption key separate from the archive.

```sh
sudo systemctl stop imessage-box.service
age-keygen -o "$HOME/box-key.txt"  # once, not for every backup
./backup.sh create /mnt/backup/box.tar.age -i "$HOME/box-key.txt"
```

The encrypted archive includes the guest disks, Mac identity, NVRAM, secrets, progress
and `box.conf`. Restart the original service after a routine backup. For migration, keep
the old box off: **don't boot two copies of the same Mac identity.**

On the destination, prepare a fresh checkout with host dependencies and KVM configured.
Run `./install.sh --check` before restoring. Use only an archive you trust: `box.conf`
is shell code and subsequent commands will load it.

```sh
./backup.sh restore /mnt/backup/box.tar.age -i "$HOME/box-key.txt"
# Review box.conf, especially BIND_ADDR and SERVER_URL, before continuing.
./vm.sh apply-config
sudo systemctl enable --now imessage-box.service
```

Restore requires an empty or missing state directory (an interrupted restore can be
retried; stale staging files are cleaned automatically). Pass `--skip-config` to keep an
existing destination config. Restore updates any mismatched `STATE_DIR` in the restored
`box.conf` to match the restore destination (or clears it when restoring to the default
`./state`). To restore elsewhere, point `BOX_CONF` at a fresh config path and set
`STATE_DIR` explicitly. For a manual VM, use `./vm.sh start` instead of the last
two commands. Check `./status.sh` and verify sign-in before retiring the original disk.

### Update the host and BlueBubbles

Back up first. Run `./update.sh --check` to compare versions (when the VM is stopped, guest
checks are skipped). `./update.sh` fast-forwards a clean `master` checkout and installs the
pinned, checksum-verified BlueBubbles release if needed; on detached release tags, tarball
installs, non-default branches, or checkouts without an `origin` remote, it skips host
updates with upgrade instructions and still checks or updates BlueBubbles from local pins.
It checks the server API (and Private API helper when it was connected), refreshes macOS
privacy permissions automatically on code-signature changes when `SIP=off`, and rolls back on
failure. `./update.sh --rollback` undoes the last recorded update, including BlueBubbles
configuration if the app changed. It does not upgrade macOS. Restart a running web console
to load new code. Stopping the console during a VM restart doesn't cancel the restart. Wait
for it to finish before starting maintenance.

## Commands

| Command | What it does |
|---|---|
| `./install.sh [--lean] [--bind tailscale\|lan\|IP] [--private-api\|--no-private-api]` | Install or resume. CLI flags persist to `box.conf`; Private API flags also update a running guest. `--check` and `--dry-run` change nothing. |
| `./status.sh [--fast] [--json]` | VM, CPU, memory, disk, service, VNC and messaging health. `--fast` shows average CPU since startup instead of taking a half-second live sample. |
| `./doctor.sh` | Diagnose install, VM, guest disk and LaunchAgents, network, sign-in and Private API issues. |
| `./web.sh [--port PORT]` | Open a local management console. |
| `./pair.sh` | Show a pairing QR code for the BlueBubbles mobile client. |
| `./backup.sh create FILE -i KEY` / `./backup.sh restore FILE -i KEY` | [Back up or migrate a stopped box](#back-up-or-move-a-box). |
| `./update.sh [--check\|--rollback]` | Check for, apply or roll back host and BlueBubbles updates. |
| `./recover.sh check\|watch\|enable\|status\|disable` | Check once, monitor continuously or manage the optional recovery timer. |
| `./proxmox.sh check` | [Check nested KVM](docs/proxmox.md) on the Proxmox node or in the guest. |
| `./compat.sh list` | Search [compatibility reports](compatibility/). Preview your own with `./compat.sh collect --status working --preview`. Nothing is uploaded. |
| `./signin.sh [--force]` | Sign in to iMessage over QMP (Apple ID + 6-digit phone code). Nothing stored or logged. |
| `./vm.sh start\|stop\|restart` | Start/stop (or `sudo systemctl restart imessage-box` when the unit is installed). |
| `./vm.sh apply-config [--dry-run]` | Validate `box.conf`, sync the systemd unit/cgroup config when installed, restart if running (rolling back unit changes on failure), and update BlueBubbles' advertised URL in the guest. |
| `./vm.sh private-api [on\|off\|status]` | Toggle or check BlueBubbles Private API (`DisableLibraryValidation` + `process-dylib`). |
| `./vm.sh vnc [on\|off\|status]` | Toggle the on-demand VNC listener (off by default in steady state). |
| `./vm.sh ssh [cmd]` | Guest shell over loopback SSH (key auth, `127.0.0.1` only). |
| `./vm.sh shot [name]` | Capture a `0600` screenshot to `state/shots/`. |
| `./vm.sh compact` | Stop the VM, reclaim sparse/zeroed space in `disk.qcow2`, and restart. |
| `./vm.sh reset` | Revert to the clean 11 GB base image in seconds (signs iMessage out; keeps SMBIOS and running/stopped state). |
| `./db.sh sync\|stats\|chats\|messages\|thread\|search\|serve` | Sync and query the host-side SQLite database (with FTS5 search and optional read-only HTTP API). |
| `./uninstall.sh [--yes] [--purge-cache]` | Stop and delete the VM, systemd units (VM, DB sync/HTTP, recovery timer), recovery polkit/sudoers rule if present, and `state/` (`--purge-cache` removes cached downloads too). |

## Local SQLite database (`./db.sh`)

Keep a fast, queryable copy of your iMessage history right on the Linux host in
`state/db/imessage.sqlite3` (mode `0600`, SQLite WAL + FTS5 full-text search). `./db.sh` reuses
`box.conf` and `state/secrets/bluebubbles-password` via `lib/common.sh` and reads only from the
BlueBubbles REST API without touching the VM disk.

```sh
./db.sh sync                                  # first run backfills; later runs sync incrementally
./db.sh stats                                 # counts, date range, DB size and last sync
./db.sh chats --unread                        # chats with unread inbound messages
./db.sh thread "Alice" --limit 30             # read a conversation chronologically
./db.sh search "flight confirmation"          # FTS5 full-text search
./db.sh messages --since 24h --json           # structured JSON for scripts and AI agents
./db.sh sql "SELECT COUNT(*) FROM messages"   # read-only SQL (mode=ro, query_only=ON)
./db.sh serve --host 127.0.0.1 --port 1235    # optional local read-only HTTP JSON API
./db.sh render-systemd --with-http            # print systemd sync timer & HTTP service units
```

Full schema documentation, HTTP endpoints, and systemd timer installation steps live in
[docs/database.md](docs/database.md).

## Deep dive

<details>
<summary><strong>What install.sh does (all 10 unattended phases)</strong></summary>

Every phase is idempotent and resumable: if interrupted (network drop, Ctrl-C, reboot), re-run
`./install.sh` and it cleans up partial temp files and continues. A lockfile prevents overlapping
runs, and QEMU daemonizes so the install survives SSH disconnects. Logs live in
`state/logs/install-*.log`; guest events in `state/logs/guest-events.log`; screenshots in
`state/shots/`.

1. **Host checks:** KVM, nested virt, AVX2, host tools, QEMU devices (`isa-applesmc`,
   `vmware-svga`, `nvme`), RAM, disk, `BIND_ADDR` and free ports.
2. **Packages:** installs missing `qemu`, `mtools`, `python3`, `curl`, `git`, `openssh`,
   `iproute2`; sets `kvm ignore_msrs=1 report_ignored_msrs=0` in
   `/etc/modprobe.d/imessage-box-kvm.conf`.
3. **Parallel downloads** (cached in `~/.cache/imessage-box`): pinned OSX-KVM (fixed git commit),
   OpenCore 1.0.8 (`macserial`, SHA-256 verified), BlueBubbles 1.9.12 (SHA-256 verified), and
   macOS Ventura recovery from Apple (chunklist-verified). Recovery starts downloading as soon as
   OSX-KVM is ready. If a mirror rejects a partial OpenCore or BlueBubbles download, the installer
   retries the full archive.
4. **Identity & secrets:** generates a unique `iMacPro1,1` serial, MLB, UUID and NIC MAC via
   `macserial`, plus random passwords and an ed25519 SSH key in `state/secrets/` (mode `0600`).
5. **OpenCore:** builds three boot images differing only in `ScanPolicy` (`install`, `recovery`,
   `run`) so the boot picker never needs a keypress, fixes the MCE reporter kext path, and sets SIP.
6. **macOS install (~30-35 min):** boots Recovery, opens Terminal with `Shift-Cmd-T`, runs
   `guest/stage1.sh` from a token-protected loopback server, erases the disk and runs
   `startosinstall` until Setup Assistant appears.
7. **Offline provisioning (~90 s):** boots Recovery and runs `guest/stage2.sh` to create the admin
   user via `dscl`, mark Setup Assistant done, write auto-login, enable SSH, disable Software
   Update, and null-route BlueBubbles' Cloudflare/ngrok tunnel domains in `/etc/hosts`.
8. **First boot (~2 min):** `guest/firstboot.sh` trims macOS bloat, installs and configures
   BlueBubbles (`dynamic-dns`, port `1234`, Private API enabled), grants TCC permissions, and
   installs the login and 60s keepalive LaunchAgents.
9. **Snapshot (~43 s on NVMe):** stops the VM cleanly, compresses the ~15 GB disk with 16-coroutine
   zstd into read-only `base.qcow2` (~11 GB), and creates a thin writable overlay.
10. **Systemd unit:** validates and writes `imessage-box.service` (mode `0644`) with cgroup
    limits, restarts an active VM when bind/sizing config changes, syncs BlueBubbles' guest
    `server_address`, and rolls back if systemd fails (`--no-service` skips systemd; missing
    systemd warns before falling back to manual start).

</details>

<details>
<summary><strong>Configuration, SIP and permissions (Private API)</strong></summary>

`./install.sh` works with no config file, or saves CLI flags (`--lean`, `--bind`,
`--private-api`, `--no-private-api`) straight to `box.conf` (gitignored). To customize manually, copy
`box.conf.example` to `box.conf` and run `./vm.sh apply-config`.

Key variables:
- `BIND_ADDR` (default `127.0.0.1`): bind target for BlueBubbles and VNC. Use a private address
  (`--bind tailscale` or LAN); never expose port `1234` or VNC to the public internet.
- `VNC_MODE` (default `ondemand`): `-vnc none` at rest; `./vm.sh vnc on|off` toggles at runtime.
  Set `always` to keep VNC open continuously.
- `RAM_MB`, `CPUS`, `INSTALL_CPUS`, `MEM_HIGH_MB`, `MEM_MAX_MB`, `CPU_QUOTA`, `IO_WEIGHT`:
  guest sizing and systemd cgroup limits (`--lean` sets `RAM_MB=3072`, `MEM_HIGH_MB=3584`,
  `MEM_MAX_MB=4096`, `CPU_QUOTA=150%`).
- `DISK_BUS` (default `nvme`): QEMU NVMe with native macOS TRIM (~11 GB base). Set `sata` for the
  legacy AHCI SATA fallback (~21 GB base).
- `BB_PORT`, `VNC_PORT`, `SSH_PORT`, `PROV_PORT`, `VM_NAME`, `SERVER_URL`: run multiple boxes on
  one host or advertise a custom reverse-proxy URL.
- `COMPRESS_BASE` (default `1`) and `TRIM_GUEST` (default `1`): zstd base compression and guest
  background-daemon trimming.
- `SIP` (default `off`) and `PRIVATE_API` (default `1`):
  - `SIP=off` (default) grants Full Disk Access, Accessibility, Contacts and Automation without VNC
    clicks, and enables BlueBubbles' Private API (`process-dylib`).
  - `SIP=on` keeps System Integrity Protection enabled; after install open VNC (`./vm.sh vnc on`)
    to grant Full Disk Access and Accessibility in System Settings, and click OK on the first
    Messages automation prompt. Private API stays off when `SIP=on`.
  - Pass `--private-api` or `--no-private-api` to `./install.sh` to set this (including on an
    existing box), or use `./vm.sh private-api on|off` anytime. `--no-private-api` keeps `SIP=off`
    for zero-click permissions without Private API injection.

</details>

<details>
<summary><strong>Things to know</strong></summary>

- **Do not update macOS.** Software Update is disabled. Major upgrades can break OpenCore boot or
  BlueBubbles. Back up `state/` before trying any manual update.
- **Protect `state/secrets/smbios-*`.** Changing serial/MLB/UUID/ROM after sign-in looks like a new
  Mac to Apple and de-registers iMessage. `./vm.sh reset` preserves them.
- **Test with a spare Apple ID first.** Generated-serial activation works in testing, but Apple can
  block VM sign-ins or flag accounts ("customer code" error).
- **Mobile push notifications** require attaching your own Firebase project in BlueBubbles server
  settings. Without Firebase, clients still sync whenever connected.
- **First-launch Messages sheets.** After sign-in, Messages may show an "Add an Email Address" or
  animated "Shared with You" modal. Dismiss it once over VNC (`./vm.sh vnc on`) so WindowServer
  does not burn software-rendering CPU animating the sheet.

</details>

<details>
<summary><strong>Repository layout</strong></summary>

```text
*.sh                installer, VM and management commands
install.sh signin.sh status.sh uninstall.sh vm.sh db.sh   entry points
web/                local management console
compatibility/      hardware reports and contribution instructions
lib/common.sh       defaults, bind resolver, BlueBubbles API & systemd unit renderers, helpers
lib/boxctl.py       QMP control, screen/keyboard automation, install server, OpenCore/SMBIOS
lib/imsgdb.py       host-side SQLite schema, FTS5, incremental BlueBubbles sync, CLI & read-only HTTP API
docs/database.md    SQLite schema reference, query examples and systemd timer setup
guest/stage1.sh     Recovery: disk erase + startosinstall
guest/stage2.sh     Recovery: offline dscl user, auto-login, ssh, first-boot payload
guest/firstboot.sh  first boot: guest trimming, BlueBubbles, Private API, keepalive, TCC
tests/              stdlib unit, mock-API, live-QMP and trace-regression tests
state/              per-box disks, SQLite DB, secrets, logs (gitignored, mode 0700)
```

</details>

## Running the checks

[CI](.github/workflows/ci.yml) runs on pull requests and pushes to `master`. It checks the
shell scripts, console JavaScript and hardware reports before installing test dependencies.
To run the tests locally, use `python3 -m unittest discover -s tests -v` from the repository
root. The live QMP test starts a temporary diskless QEMU process. You don't need a macOS
installation or an Apple account. Tests that require unavailable host tools report a skip.

## Licensing and terms

- **This repository:** MIT (see [LICENSE](LICENSE)). Covers these scripts only.
- **Apple:** macOS's licence (EULA) only permits running macOS on Apple-branded hardware. Running
  it in a VM on other hardware breaks those terms; you are responsible for whether you do. This
  repository contains no Apple software: recovery and macOS download from Apple at install time,
  and the Apple SMC key QEMU needs is read from the OSX-KVM checkout, not shipped here.
- **OSX-KVM** (<https://github.com/kholia/OSX-KVM>) is downloaded at install time, not vendored,
  and is pinned by git commit rather than SHA-256 verified.
- **OpenCore** (BSD-3-Clause) and **BlueBubbles** (Apache-2.0) are downloaded from their GitHub
  releases with SHA-256 verification.
- iMessage is Apple's service; using an unofficial client can get an Apple ID restricted.
