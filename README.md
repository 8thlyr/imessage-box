# imessage-box

**Turn a spare Linux box into a headless iMessage server with one script.** `imessage-box` builds a
trimmed macOS 13 (Ventura) KVM virtual machine running [BlueBubbles](https://bluebubbles.app) with
Private API enabled, giving your phone, desktop, scripts and AI agents full iMessage access without
buying a Mac mini.

## Why run this on a leftover server

- **Full iMessage from anywhere.** Send and receive texts, photos, videos and group chats from
  Android, Windows, Linux or web using BlueBubbles clients, plus Private API features (tapbacks,
  inline replies, typing indicators, edits, unsends and read receipts) enabled out of the box.
- **Simple HTTP and WebSocket API.** Wire alerts, home automation or an AI assistant into real
  iMessage without a paid relay. Your messages stay on your own machine.
- **Small enough for an old NUC, OptiPlex or 8 GB laptop.** macOS runs headless with VNC off,
  non-iMessage background daemons stripped out, a zstd-compressed base image, and systemd cgroup
  caps so it sits quietly next to other homelab services.

## Measured footprint

Measured across a 6-core Intel i5-10400 (Arch/Omarchy, live signed-in iMessage with BlueBubbles
1.9.12 and Private API connected) and a 4-vCPU AMD EPYC box (Ubuntu 24.04, NVMe default):

| Metric | Measured steady state | Notes |
|---|---|---|
| Host CPU (idle) | **3-6% of one core** | Untrimmed headless Ventura spins at ~150-200% CPU without audio hardware |
| Host RAM (RSS) | **~2.0-2.1 GB resident** | 3 GB guest (`--lean`), plus ~1 GB in host swap/zram; default profile is 4 GB |
| Disk on host | **~11-12 GB (NVMe)** | 11 GB zstd read-only `base.qcow2` + thin overlay, native macOS `TRIM Support: Yes` (~32 GB install peak; legacy `DISK_BUS=sata` is ~21.5 GB) |
| Open VNC port | **None** | `-vnc none` at rest; `./vm.sh vnc on` opens VNC on demand |
| Install time | **~35-42 min unattended** | Install automatically boosts vCPUs (`INSTALL_CPUS`) and runs `cache=unsafe`, then drops to lean `run` mode; zstd snapshot takes ~43 s |
| Memory & CPU caps | **Enforced by systemd** | `MemoryHigh=3.5G`, `MemoryMax=4G`, `CPUQuota=150%`, `Nice=10`, `OOMScoreAdjust=200` |

## Quickstart

```sh
git clone https://github.com/8thlyr/imessage-box.git && cd imessage-box
./install.sh --check                  # verify KVM, AVX2, RAM and disk (changes nothing)
./install.sh --lean --bind tailscale  # 3 GB lean profile bound to your Tailscale IP (~45 min unattended)
./signin.sh                           # enter your Apple ID and the 6-digit code from your iPhone
./status.sh                           # verify VM, BlueBubbles API, Private API helper and account
```

For a default 4 GB install bound only to `127.0.0.1`, run `./install.sh` with no flags. Other
`--bind` options are `lan` (auto-detects your LAN IPv4), `loopback`, or an explicit IP address.

`install.sh` downloads macOS straight from Apple, installs it, skips Setup Assistant, trims
background bloat, installs BlueBubbles, grants privacy permissions, enables the Private API, and
registers a boot-time systemd service. The only interactive step is `./signin.sh`, because Apple
sends a 6-digit code to your trusted device.

> **Unofficial.** This project is not affiliated with, endorsed by or supported by Apple Inc. or
> BlueBubbles. macOS and iMessage belong to Apple. You must follow Apple's macOS licence, which
> only permits macOS on Apple-branded hardware, and Apple's terms for iMessage. See
> [Licensing and terms](#licensing-and-terms).

## Connect a client or send your first API message

Once `./status.sh` exits `0`, grab your URL and generated password:

```sh
./status.sh
cat state/secrets/bluebubbles-password
```

- **Phone, desktop or web client:** Install any [BlueBubbles client](https://bluebubbles.app/downloads),
  enter the URL from `./status.sh` and the password above, then turn on **Private API Features** in
  the client's settings for tapbacks, replies, typing indicators, edits and unsends.
- **Send a text from curl:**

```sh
BB_URL="http://127.0.0.1:1234"   # or the client URL from ./status.sh
BB_PW="$(cat state/secrets/bluebubbles-password)"

# Verify the server and Private API helper
curl -fsS -G "$BB_URL/api/v1/server/info" --data-urlencode "password=$BB_PW"

# Send an iMessage to an existing chat GUID (find GUIDs via POST /api/v1/chat/query)
curl -fsS -X POST "$BB_URL/api/v1/message/text?password=$BB_PW" \
  -H 'Content-Type: application/json' \
  -d '{"chatGuid":"iMessage;-;+15551234567","message":"Hello from Linux","tempGuid":"test-1"}'
```

Full REST and webhook reference:
<https://docs.bluebubbles.app/server/developer-guides/rest-api-and-webhooks>.

## How it stays small and quiet

Most macOS-in-KVM setups burn two CPU cores at idle, keep VNC open permanently and bloat to 40+ GB.
`imessage-box` trims each layer without breaking iMessage:

1. **Headless QEMU with on-demand VNC.** Steady state launches with `-display none -vnc none`,
   `-nodefaults`, `-machine q35,vmport=off`, `-rtc base=utc,clock=host,driftfix=slew`, and 16 MiB
   virtual VRAM. QMP `screendump` and `input-send-event` still work for `./signin.sh` and
   `./vm.sh shot`, and `./vm.sh vnc on` opens VNC at runtime via QMP `display-update`.
2. **Surgical macOS guest trimming (`TRIM_GUEST=1`).** First boot turns off Spotlight indexing,
   Time Machine local snapshots, Siri, Photos ML (`photoanalysisd`, `mediaanalysisd`), telemetry,
   and WindowServer transparency/animations (which otherwise run on CPU software rendering). It
   also disables `AirPlayXPCHelper`, `coreaudiod`, `ContextStoreAgent` and `AirPlayUIAgent`, which
   otherwise loop at 150-200% CPU on a headless VM with no audio hardware. Core messaging daemons
   (`imagent`, `imtransferagent`, `identityservicesd`, `apsd`, `accountsd`, `akd`, `securityd`,
   `tccd`) are left intact.
3. **NVMe with native macOS TRIM + zstd base image.** The guest disk uses QEMU's emulated NVMe
   controller (`DISK_BUS=nvme`), which enables native macOS `IONVMeFamily` TRIM (`TRIM Support:
   Yes`) so deleted installer data and old attachments actually free host blocks. The clean
   post-install disk (~15 GB) compresses with 16-coroutine zstd in ~43 seconds into a read-only
   `base.qcow2` (**~11 GB**) with a small writable overlay (`disk.qcow2`) on top. `./vm.sh compact`
   reclaims overlay growth offline, and `./vm.sh reset` returns to the clean base in seconds while
   keeping your Mac SMBIOS identity.
4. **Fast install, lean runtime.** During install, Recovery and first boot, QEMU automatically uses
   extra host vCPUs (`INSTALL_CPUS`, power-of-2 up to 8), `nice 0`, and `cache=unsafe` on the
   disposable installer disk, then drops back to steady-state `CPUS=2`, `Nice=10`, and safe disk
   caching once installed.
5. **Systemd cgroup guardrails.** The installed unit enforces `MemoryHigh`, `MemoryMax`,
   `MemorySwapMax`, `CPUQuota`, `IOWeight=50`, `Nice=10` and `OOMScoreAdjust=200` so the VM cannot
   starve other services on a shared box.
6. **Self-healing BlueBubbles + native Private API.** A 60-second guest LaunchAgent pings
   BlueBubbles locally and relaunches it if two pings fail. With `SIP=off` (default), first boot
   disables macOS library validation and enables BlueBubbles' bundled `BlueBubblesHelper.dylib`
   (`process-dylib` mode, no MacForge required).

## Requirements

| | |
|---|---|
| CPU | x86_64 with VT-x or AMD-V, and AVX2 (Intel Haswell 2013+ or AMD Ryzen/EPYC; Raspberry Pi / ARM will not work). Tested on both Intel and AMD. |
| Virtualization | `/dev/kvm`. On a cloud VM that means nested virtualization must be on (GCP `--enable-nested-virtualization`, Azure Dv3/Ev3+, Proxmox `cpu: host`, or bare metal). `install.sh` detects a VM without it and says so. |
| RAM | **3.5 GB free** for `--lean` (3 GB guest; good for 6-8 GB servers) or **4.5 GB free** for the 4 GB default. |
| Disk | ~32 GB free during install with the default NVMe bus (plus ~2 GB download cache); settles to an **~11 GB** zstd read-only base plus a thin overlay with native macOS TRIM. Legacy `DISK_BUS=sata` peaks around ~45 GB and settles at ~21 GB. |
| Distro | Arch and Debian/Ubuntu (both tested end to end), plus Fedora (openSUSE best effort). Packages are installed with your package manager; `sudo` is used for that, the kvm module setting and the systemd unit. RHEL/CentOS `qemu-kvm` lacks `isa-applesmc` and will not work. |
| Network | Outbound HTTPS to Apple (macOS download, iMessage) and GitHub (OSX-KVM, OpenCore, BlueBubbles). |

Run `./install.sh --check` first to verify whether a host qualifies. It changes nothing.

## What install.sh does

Every step is idempotent and resumable: if it stops (network drop, reboot, Ctrl-C), re-run
`./install.sh` and it cleans up half-written temp files and continues where it left off. A lockfile
prevents overlapping runs. The VM runs as a daemonized QEMU process, so it keeps installing even if
your SSH session closes. Logs go to `state/logs/install-*.log`; guest progress to
`state/logs/guest-events.log`; screenshots of each phase to `state/shots/`.

1. **Host checks**: KVM, nested virt, AVX2, host tools, QEMU device support, RAM, disk, `BIND_ADDR`
   and free ports.
2. **Packages**: qemu, mtools, python3, curl, git, openssh, iproute2; sets `kvm ignore_msrs=1
   report_ignored_msrs=0` (`/etc/modprobe.d/imessage-box-kvm.conf`), without which macOS crashes at
   boot.
3. **Downloads**, cached in `~/.cache/imessage-box` and checksummed: OSX-KVM at a pinned commit,
   OpenCore 1.0.8 (for `macserial`), BlueBubbles 1.9.12, and the macOS Ventura recovery image from
   Apple (verified against Apple's chunklist).
4. **Identity**: a unique iMacPro1,1 serial, MLB, system UUID and ROM (NIC MAC), generated with
   `macserial` and stored in `state/secrets/` (mode 600). Random passwords for macOS, BlueBubbles
   and VNC live there too. Nothing secret is printed or logged.
5. **OpenCore**: three images differing only in `ScanPolicy` (`install`, `recovery`, `run`), so no
   boot-picker keypress is ever needed. Fixes the MCE reporter kext path and configures SIP.
6. **macOS install** (~30-35 min): boots Recovery, opens Terminal with Shift-Cmd-T, runs
   `guest/stage1.sh` from a token-protected loopback server, erases the disk and runs
   `startosinstall`. Waits for Setup Assistant on screen.
7. **Provisioning from Recovery** (~2-3 min): `guest/stage2.sh` creates the admin user offline with
   `dscl`, marks Setup Assistant done, writes auto-login, enables SSH, disables updates and blocks
   BlueBubbles' Cloudflare/ngrok tunnel hosts.
8. **First boot** (~2 min): `guest/firstboot.sh` trims non-iMessage macOS bloat, installs and
   configures BlueBubbles (password, port 1234, dynamic-DNS mode, no tunnels, Private API enabled),
   grants TCC privacy permissions, and installs the login and keepalive LaunchAgents.
9. **Snapshot** (~45 s on NVMe): compresses the clean ~15 GB disk with 16-coroutine zstd into
   read-only `base.qcow2` (~11 GB) and creates a thin writable overlay.
10. **Service**: writes `imessage-box.service` (mode 644) with cgroup limits and starts it at boot.
    `--no-service` skips systemd.

`./install.sh --smoke-test` stops after step 5 plus a Recovery boot: it proves the host boots macOS
and that Terminal automation works without erasing or installing anything (about 2 minutes once the
~1 GB cache is warm).

## Commands

| Command | What it does |
|---|---|
| `./install.sh [--lean] [--bind tailscale\|lan\|IP]` | Install (or resume). Flags persist to `box.conf`. `--check` and `--dry-run` change nothing. |
| `./status.sh` | VM state, live CPU %, RSS, disk sizes, systemd unit, VNC, BlueBubbles, Private API helper and iMessage account. Exit 0 = ready, 2 = not signed in. |
| `./signin.sh` | Apple ID sign-in via QMP typing. `--force` to redo it. |
| `./vm.sh start\|stop\|restart` | Start/stop (use `sudo systemctl ... imessage-box` when the unit is installed). |
| `./vm.sh apply-config [--dry-run]` | Sync systemd cgroup limits and config from `box.conf` and restart if running. |
| `./vm.sh private-api [on\|off\|status]` | Toggle or check BlueBubbles Private API (`DisableLibraryValidation` + `process-dylib`). |
| `./vm.sh vnc [on\|off\|status]` | Toggle the on-demand VNC listener (off by default in steady state). |
| `./vm.sh ssh [cmd]` | Shell in the guest (key auth, 127.0.0.1 only). |
| `./vm.sh shot [name]` | Screenshot to `state/shots/` (mode 600). |
| `./vm.sh compact` | Stop the VM, reclaim sparse/zeroed space in `disk.qcow2`, and restart. |
| `./vm.sh reset` | Revert to the clean post-install base image (signs iMessage out; keeps SMBIOS). |
| `./uninstall.sh [--yes] [--purge-cache]` | Stop and delete the VM, unit and `state/` (`--purge-cache` removes downloads too). |

## Configuration

`./install.sh` works with no config file, or saves CLI flags (`--lean`, `--bind`, `--no-private-api`)
into `box.conf` automatically. To customize manually, copy `box.conf.example` to `box.conf`
(gitignored) and run `./vm.sh apply-config` afterwards.

Key settings:

- `BIND_ADDR` (default `127.0.0.1`): host address for BlueBubbles and VNC. Use a private address
  such as your Tailscale IP (`--bind tailscale`). Never expose port 1234 or VNC to the public
  internet: BlueBubbles uses one shared password and VNC uses an 8-character password.
- `VNC_MODE` (default `ondemand`): keeps VNC disabled in steady state (`-vnc none`); toggle with
  `./vm.sh vnc on|off`. Set `always` to keep VNC open continuously.
- `RAM_MB`, `CPUS`, `MEM_HIGH_MB`, `MEM_MAX_MB`, `CPU_QUOTA`, `IO_WEIGHT`: VM size and systemd
  cgroup limits. `--lean` sets `RAM_MB=3072`, `MEM_HIGH_MB=3584`, `MEM_MAX_MB=4096`, `CPU_QUOTA=150%`.
- `BB_PORT`, `VNC_PORT`, `SSH_PORT`, `PROV_PORT`, `VM_NAME`: run multiple boxes on one host.
- `SERVER_URL`: client-facing URL BlueBubbles advertises, if different from `http://BIND_ADDR:BB_PORT`.
- `COMPRESS_BASE` (default `1`) and `TRIM_GUEST` (default `1`): zstd base compression and guest
  background-daemon trimming.
- `DISK_BUS` (default `nvme`): QEMU NVMe controller with native macOS TRIM (`~11 GB` zstd base).
  Set `sata` for legacy AHCI SATA fallback (`~21 GB` zstd base).
- `INSTALL_CPUS` (default: auto power-of-2 up to 8): temporary vCPU count used during install,
  Recovery and first boot before dropping back to `CPUS` in steady state.
- `SIP` (default `off`) and `PRIVATE_API` (default `1`): see below.

### SIP, permissions and Private API

**Trade-off:** `SIP=off` (default) lets first boot grant BlueBubbles its privacy permissions
(Full Disk Access, Accessibility, Contacts, Automation) with no clicks, and enables BlueBubbles'
Private API (`process-dylib` helper injection into Messages) for tapbacks, replies, typing
indicators, edits and unsends. `SIP=on` keeps macOS System Integrity Protection enabled, at the cost
of manual toggles over VNC and no Private API.

With `SIP=on`, after install open VNC (`./vm.sh vnc on`), open System Settings > Privacy & Security,
and turn on BlueBubbles under Full Disk Access and Accessibility. The first sent message prompts to
let BlueBubbles control Messages (click OK). `install.sh` warns when manual clicks are needed.

Pass `--no-private-api` (or set `PRIVATE_API=0`) to keep `SIP=off` for unattended permissions while
leaving Private API disabled. You can switch anytime later with `./vm.sh private-api on|off`.

## Things to know

- **Do not update macOS.** Software Update is turned off. A major upgrade can break OpenCore boot or
  BlueBubbles. Back up `state/` before attempting any manual update.
- **Keep `state/secrets/smbios-*`.** Those files are your Mac's identity. Changing them after
  sign-in looks like a new Mac to Apple and de-registers iMessage. `./vm.sh reset` preserves them.
- **Apple may refuse a VM.** Generated-serial activation works in testing, but Apple can block a VM
  or flag an account ("customer code" error). Test with a spare Apple ID first.
- **Push notifications** to the BlueBubbles mobile app require a Firebase project attached in
  BlueBubbles server settings. Without Firebase, clients still sync whenever connected.
- **First-launch Messages sheets.** After sign-in, Messages may show an "Add an Email Address" or
  animated "Shared with You" sheet. Dismiss it once over VNC (`./vm.sh vnc on`) so WindowServer does
  not spend CPU animating the modal.

## Licensing and terms

- **This repository**: MIT (see `LICENSE`). Covers these scripts only.
- **Apple**: macOS's licence (EULA) only permits running macOS on Apple-branded hardware. Running it
  in a VM on other hardware breaks those terms; you are responsible for whether you do. This
  repository contains no Apple software: recovery and macOS download from Apple's servers at install
  time, and the Apple SMC key QEMU needs is read from the OSX-KVM checkout, not shipped here.
- **OSX-KVM** (<https://github.com/kholia/OSX-KVM>) is downloaded at install time, not vendored.
- **OpenCore** (BSD-3-Clause) and **BlueBubbles** (Apache-2.0) are downloaded from their GitHub
  releases with SHA-256 verification.
- iMessage is Apple's service; using it through an unofficial client can get an Apple ID restricted.

## Layout

```text
install.sh signin.sh status.sh uninstall.sh vm.sh   entry points
lib/common.sh       config defaults, bind resolver, systemd unit renderer, helpers
lib/boxctl.py       QMP, screen/keyboard automation, install server, OpenCore/SMBIOS/kcpassword
guest/stage1.sh     Recovery: erase + startosinstall
guest/stage2.sh     Recovery: offline user, auto-login, ssh, first-boot payload
guest/firstboot.sh  first boot: guest trimming, BlueBubbles, Private API, keepalive, permissions
tests/              stdlib unit, live-QMP, and trace-regression tests
state/              per-box disks, secrets, logs (gitignored)
```
