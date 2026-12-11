# Test report

## 2026-12-10: Lean profile, live iMessage sign-in and Private API verification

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

- **TRIM on SATA:** macOS ignores `trimforce enable` across QEMU power cycles on `ich9-ahci` SATA,
  so deleted clusters stay allocated in the base image (~21 GB zstd vs 8.7 GiB guest used).
  `./vm.sh compact` reclaims overlay growth offline; `DISK_BUS=nvme` is available to test native
  macOS TRIM.
- **Other distros and hardware:** Debian/Ubuntu, Fedora, openSUSE, AMD Ryzen hosts, cloud nested
  KVM, `SIP=on` manual permissions, and the `dmg2img` fallback path have not yet been run end to
  end by the author.
