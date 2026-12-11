# Test report

## 2026-12-10 (run B): Ubuntu 24.04 + AMD EPYC + NVMe install optimization

Tested end to end on an isolated `boat.dev` cloud VM (Ubuntu 24.04.4 LTS, 4-vCPU AMD EPYC with
nested AMD-V + AVX2, 8 GB RAM, QEMU 8.2.2) running `./install.sh --lean` with `DISK_BUS=nvme` and
install-time boost (`INSTALL_CPUS=4`, `nice 0`, `cache=unsafe` during install/recovery/firstboot,
fast boot-1 loginwindow reboot, 16-coroutine zstd snapshot).

| Metric | Before (SATA, bare metal Intel) | After (NVMe, nested AMD EPYC Ubuntu 24.04) |
|---|---|---|
| Post-Setup Assistant teardown | 63 s | **19 s** (3.3x faster) |
| First boot (incl. auto-login reboot + Private API) | 5 min 03 s | **2 min 03 s** (2.5x faster) |
| Uncompressed post-install disk | 27 GB | **15 GB** (44% smaller) |
| Zstd read-only `base.qcow2` | 21 GB | **11 GB** (48% smaller) |
| Zstd snapshot compression time | 5 min 29 s | **43 s** (7.6x faster) |
| Native macOS TRIM | No (`ich9-ahci`) | **Yes (`QEMU NVMe Ctrl`)** |
| Private API after boot & `./vm.sh reset` | Off by default | **`private_api: true`, `helper_connected: true`** |
| Total wall clock (nested cloud KVM) | 46 min 24 s (bare metal) | **42 min 42 s** (even under nested KVM) |

Also verified:
- `./vm.sh compact` completed in 4 s and restarted cleanly.
- `./vm.sh reset` restored the 11 GB NVMe base and reconnected BlueBubbles + Private API helper in
  81 s.
- Isolated Intel i5-10400 + Arch + QEMU 11.1.4 `--smoke-test` with `DISK_BUS=nvme` and 8-vCPU
  install boost reached `stage1-dryrun-ok` on `/dev/disk0` in **67 s**.

## 2026-12-10 (run A): Lean profile, live iMessage sign-in and Private API verification

Installed end to end on a 6-core Intel i5-10400 host running Arch/Omarchy Linux (QEMU 11.1.4, KVM,
btrfs root) with the 3 GiB lean profile (`--lean`), signed in to a real iMessage account, and
verified with BlueBubbles 1.9.12 Private API (`process-dylib` mode) active.

### Measured timings and steady-state footprint

| Metric | Measured value |
|---|---|
| Unattended install to BlueBubbles API | **40 min 44 s** |
| Total including zstd base compression (`27 G -> 21 G`) | **46 min 24 s** |
| Peak disk usage during install + compression | **~44 GB** (lowest free stayed 50 GiB) |
| Steady-state disk (`base.qcow2` + overlay) | **21 GB** read-only zstd base + **0.5 GB** overlay (guest reports 8.7 GiB used) |
| Steady-state host RAM (`RAM_MB=3072`) | **2,070 MB (~2.0 GiB) RSS** + ~1 GiB in host swap/zram (capped at `MemoryHigh=3.5G`, `MemoryMax=4G`) |
| Steady-state host CPU (signed in, Private API on) | **4.5-6.0% of one core** (`CPUQuota=150%`, `Nice=10`, `IOWeight=50`) |
| VNC at rest | **Off** (`-vnc none`, toggled on demand via `./vm.sh vnc on`) |
| BlueBubbles API | `server_version: 1.9.12`, `os_version: 13.7.8`, `private_api: true`, `helper_connected: true` |

### Bugs found and fixed from the live install trace

1. **QEMU flags that hang Ventura boot:** `-device qemu-xhci,id=xhci,p2=4,p3=0` and
   `detect-zeroes=unmap,l2-cache-size=8M` on the guest `qcow2` both froze macOS 13 before Setup
   Assistant. Bisected by booting one flag group at a time, reverted to safe defaults, and guarded
   with an automated test executing `vm.sh`'s `qemu_args`.
2. **Headless CPU spins (~150-200% CPU):**
   - Without audio hardware, `AirPlayXPCHelper` looped on `com.apple.coremedia.routingcontext.xpc`
     and dragged `coreaudiod` and `launchd` with it (adding a null USB audio device did not help).
   - After Apple ID sign-in, `ContextStoreAgent` and `AirPlayUIAgent` spun at ~148% CPU.
   - Disabling `com.apple.AirPlayXPCHelper`, `com.apple.audio.coreaudiod`,
     `com.apple.ContextStoreAgent` and `com.apple.AirPlayUIAgent` inside `TRIM_GUEST=1` dropped
     idle CPU to **4.5-6% of one core** while leaving all iMessage/IDS/APNs daemons untouched.
   - Also observed Messages' animated "Shared with You" first-launch sheet holding `WindowServer`
     at ~20% CPU on software rendering; dismissing it dropped CPU immediately back to 4.5-6%.
3. **Systemd unit permissions under `umask 077`:** `ensure_state_dirs` set `umask 077` globally,
   which caused `sudo tee` to create `0600` files in `/etc/systemd/system/` and `/etc/modprobe.d/`.
   Fixed with `(umask 022; ...)` and explicit `chmod 644`.
4. **Private API verification (BlueBubbles 1.9.12):** Official docs
   (<https://docs.bluebubbles.app/private-api/installation>, verified 2026-12-10) confirm MacForge
   is deprecated in favor of `process-dylib` injection using the bundled `BlueBubblesHelper.dylib`.
   With OpenCore `csr-active-config = EF0F0000` (`SIP=off`), setting
   `DisableLibraryValidation -bool true` and `enable_private_api=1` (`private_api_mode=process-dylib`)
   connected the helper immediately (`private_api: true`, `helper_connected: true`) with no reboot
   and ~0% steady-state CPU overhead once the Messages window is dismissed/hidden.
5. **Preflight and resumability hardening:** Made `--check` and `--dry-run` strictly read-only,
   added dynamic zstd free-space check (`disk_gb + 2`), concurrency lock (`flock`), atomic overlay
   swap, `NoNewPrivs`/`sudo` preflight checks, live `/proc/$pid/stat` CPU sampling in `status.sh`,
   leftover-server CLI flags (`--lean`, `--bind tailscale|lan|IP`, `--no-private-api`), and
   `./vm.sh apply-config` + `./vm.sh private-api`.

### Automated checks

- `bash -n *.sh lib/*.sh guest/*.sh`: pass (all 9 scripts)
- `shellcheck -x *.sh lib/*.sh guest/*.sh` (ShellCheck 0.11.0): pass (0 warnings)
- `python3 -m unittest discover -s tests -v`: **23/23 OK** (unit, live QEMU 11.1.4 QMP
  `vnc-status`/`shot`/`vnc-on`/`vnc-off`/`quit`, and trace regressions)

---

## 2026-11-25: Initial unattended install verification

`./install.sh` ran three times end to end on the same Intel i5-10400 host (QEMU 11.1.3, 2 vCPU,
4 GB RAM, 64 GB thin disk). Runs 1 and 2 uncovered auto-login first-boot timing, animated Setup
Assistant detection, and resume disk-space accounting bugs, all fixed before Run 3. Run 3 completed
from bare host to answering BlueBubbles API in **41 min 26 s** unattended, including verified
`systemctl restart`, `./vm.sh reset`, and `./uninstall.sh --yes --purge-cache`.

## Known gaps and untested environments

- **Other distros and paths:** Fedora, openSUSE, `SIP=on` manual permissions, and the `dmg2img`
  fallback path have not yet been run end to end by the author (Arch/Intel and Ubuntu 24.04/AMD
  EPYC are both verified end to end).
