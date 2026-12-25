# Running `imessage-box` on Proxmox VE (Nested Virtualization)

Run `imessage-box` inside a dedicated **Debian x86_64 QEMU/KVM VM** on Proxmox VE with nested virtualization enabled. **Do not use an LXC container**: LXC shares the Proxmox host kernel, cannot safely isolate nested KVM/QEMU or `kvm.ignore_msrs` tuning, and binding `/dev/kvm` into a privileged container is fragile.

## Recommended Debian VM Spec

| Setting | Recommendation | Notes |
| --- | --- | --- |
| Guest OS | Debian 12 or 13 (`x86_64`, `ostype: l26`) | Standard full QEMU/KVM VM (not LXC) |
| CPU type | `host` (`kvm: 1`) | Passes `vmx`/`svm` and `avx2` (required by macOS Ventura) |
| vCPUs | 2–4 cores | 4 cores speeds up the initial macOS install |
| RAM | 6 GiB+ (or 5 GiB with `./install.sh --lean`) | Set `balloon: 0` to avoid host reclaim pressure while macOS runs |
| Disk | 50–64 GB (`virtio-scsi`, `discard=on`) | Install peaks ~32 GB (NVMe) and settles around ~11 GB |

Physical Proxmox host requirements: x86_64 CPU with Intel VT-x (`vmx`) or AMD-V (`svm`) enabled in BIOS/UEFI **and** AVX2.

## 1. Check & Enable Nested KVM on the Proxmox VE Host

Use a separate, trusted checkout on the Proxmox host. The helper reads `box.conf` as shell
code. Don't run it as root from a checkout other users can modify. Start with a read-only check:

```bash
./proxmox.sh check
```

If host nested KVM is disabled, enable it manually (the helper never modifies host kernel modules or triggers reboots):

**Intel (`kvm_intel`):**
```bash
cat /sys/module/kvm_intel/parameters/nested          # Y or 1 means enabled
echo "options kvm-intel nested=Y" > /etc/modprobe.d/imessage-box-nested.conf
# Reload only when ALL VMs on the node are stopped (or reboot at a maintenance window):
modprobe -r kvm_intel && modprobe kvm_intel
```

**AMD (`kvm_amd`):**
```bash
cat /sys/module/kvm_amd/parameters/nested            # 1 or Y means enabled
echo "options kvm-amd nested=1" > /etc/modprobe.d/imessage-box-nested.conf
# Reload only when ALL VMs on the node are stopped (or reboot at a maintenance window):
modprobe -r kvm_amd && modprobe kvm_amd
```

## 2. Configure the Debian Guest VM on the Proxmox Host

Stop the Debian VM cleanly first (`qm shutdown <vmid>`), preview the exact `qm set` change, then apply it:

```bash
./proxmox.sh plan <vmid>            # read-only dry-run (also: ./proxmox.sh apply <vmid> --dry-run)
./proxmox.sh apply <vmid>           # requires VM to be stopped; preserves unrelated cpu/VM config
qm start <vmid>                     # cold start required (in-guest reboot does not apply CPU changes)
```

What `./proxmox.sh apply <vmid>` changes:
- Sets the VM CPU type to `host` while preserving unrelated `cpu:` sub-options (such as `hidden=1`, `hv-vendor-id`, `phys-bits`, and non-conflicting `flags=`) and leaving all other VM config keys untouched.
- Removes only blocking negative CPU flags (`-vmx`, `-svm`, `-nested-virt`, `-avx2`) if present.
- Sets `--kvm 1` only if `kvm: 0` was explicitly configured.
- Refuses to modify running VMs, locked VMs, templates, or LXC containers, and never stops, starts, or reboots VMs automatically.

## 3. Verify & Install Inside the Debian Guest VM

Inside the Debian VM (as your normal user with `sudo`, not `root`):

```bash
./proxmox.sh check
./install.sh --check
./install.sh                         # or ./install.sh --lean --bind tailscale
```

`./install.sh` handles guest packages, `/dev/kvm` permissions, and `kvm` `ignore_msrs=1 report_ignored_msrs=0` inside the Debian VM.

## Caveats

- **Live migration:** Proxmox VE does not support live migration of VMs using `cpu: host` / nested virtualization across mismatched hosts.
- **Custom `args:`:** If your VM config contains a raw `args: -cpu ...` override, `./proxmox.sh` fails the check and leaves `args:` untouched; review it manually.
- **Blocking VM settings:** `./proxmox.sh check --vmid <vmid>` fails (and does not report the host as ready) when the VM has pending config changes, custom `args: -cpu`, less than 5 GiB RAM, fewer than 2 vCPUs, or a non-Linux `ostype`.
- **Testing:** The helper has automated tests with simulated `qm` output. The nested Ubuntu
  install in [REPORT.md](../REPORT.md) used cloud KVM, not a physical Proxmox node.

## Official Proxmox VE Sources

- [Proxmox VE Wiki: Nested Virtualization](https://pve.proxmox.com/wiki/Nested_Virtualization)
- [Proxmox VE Administration Guide: Qemu/KVM Virtual Machines (`chapter-qm`)](https://pve.proxmox.com/pve-docs/chapter-qm.html)
- [Proxmox VE Manual Page: `qm(1)`](https://pve.proxmox.com/pve-docs/qm.1.html)
- [Proxmox VE Administration Guide: Proxmox Container Toolkit (`chapter-pct`)](https://pve.proxmox.com/pve-docs/chapter-pct.html)
