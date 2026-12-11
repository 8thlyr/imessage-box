#!/usr/bin/env python3
"""Regression tests guarding against failures seen in real imessage-box installs."""
import glob
import os
import re
import socket
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_repo_file(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


def pick_temp_parent(min_gb=46):
    """Pick a writable temp parent with >= min_gb free (avoids false failures on small /tmp tmpfs)."""
    for candidate in (tempfile.gettempdir(), "/var/tmp", os.path.expanduser("~")):
        if not os.path.isdir(candidate) or not os.access(candidate, os.W_OK):
            continue
        st = os.statvfs(candidate)
        free_gb = (st.f_bavail * st.f_frsize) // (1024 ** 3)
        if free_gb >= min_gb:
            return candidate
    return None


class TestTraceRegressions(unittest.TestCase):
    def test_all_shell_scripts_pass_bash_n(self):
        scripts = sorted(
            glob.glob(os.path.join(REPO, "*.sh"))
            + glob.glob(os.path.join(REPO, "lib", "*.sh"))
            + glob.glob(os.path.join(REPO, "guest", "*.sh"))
        )
        self.assertGreaterEqual(len(scripts), 9)
        for path in scripts:
            res = subprocess.run(["bash", "-n", path], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"bash -n failed for {path}: {res.stderr}")

    def test_common_defaults_are_safe(self):
        with tempfile.TemporaryDirectory() as d:
            env = os.environ.copy()
            env["BOX_CONF"] = os.path.join(d, "no-such-box.conf")
            cmd = (
                f'. "{REPO}/lib/common.sh" && '
                'printf "%s\\n" '
                '"BIND_ADDR=$BIND_ADDR" '
                '"VNC_MODE=$VNC_MODE" '
                '"DISK_BUS=$DISK_BUS" '
                '"COMPRESS_BASE=$COMPRESS_BASE" '
                '"TRIM_GUEST=$TRIM_GUEST" '
                '"SNAPSHOT=$SNAPSHOT" '
                '"RAM_MB=$RAM_MB" '
                '"CPUS=$CPUS" '
                '"SIP=$SIP" '
                '"PRIVATE_API=$PRIVATE_API"'
            )
            out = subprocess.check_output(["bash", "-c", cmd], env=env, text=True)
            vals = dict(line.split("=", 1) for line in out.strip().splitlines())
            self.assertEqual(vals["BIND_ADDR"], "127.0.0.1")
            self.assertEqual(vals["VNC_MODE"], "ondemand")
            self.assertEqual(vals["DISK_BUS"], "nvme")
            self.assertEqual(vals["COMPRESS_BASE"], "1")
            self.assertEqual(vals["TRIM_GUEST"], "1")
            self.assertEqual(vals["SNAPSHOT"], "1")
            self.assertEqual(vals["RAM_MB"], "4096")
            self.assertEqual(vals["CPUS"], "2")
            self.assertEqual(vals["SIP"], "off")
            self.assertEqual(vals["PRIVATE_API"], "1")

    def test_vm_qemu_args_guard_ventura_boot_hangs(self):
        """Ventura hangs before Setup Assistant with qemu-xhci p2=4,p3=0 or qcow2 detect-zeroes/l2-cache."""
        vm_src = read_repo_file("vm.sh")
        # Extract everything up to the top-level dispatch `case "${1:-}" in` so we can call qemu_args directly.
        body = vm_src.split('case "${1:-}" in')[0]
        with tempfile.TemporaryDirectory() as d:
            vmd = os.path.join(d, "state", "vm")
            sec = os.path.join(d, "state", "secrets")
            os.makedirs(vmd)
            os.makedirs(sec)
            with open(os.path.join(vmd, "osk"), "w") as f:
                f.write("dummy-osk\n")
            with open(os.path.join(sec, "smbios-rom-mac"), "w") as f:
                f.write("52:54:00:11:22:33\n")
            harness = os.path.join(d, "harness.sh")
            with open(harness, "w") as f:
                f.write(body.replace('"$(dirname "$0")/lib/common.sh"', f'"{REPO}/lib/common.sh"'))
                f.write('\nqemu_args "$1"\nprintf "%s\\n" "${ARGS[@]}"\n')

            env = os.environ.copy()
            env["BOX_CONF"] = os.path.join(d, "no-box.conf")
            env["STATE_DIR"] = os.path.join(d, "state")

            for mode in ("run", "install"):
                out = subprocess.check_output(["bash", harness, mode], env=env, text=True)
                args = out.splitlines()
                joined = "\n".join(args)

                # Must NOT reintroduce the two bisected Ventura boot-hang flags.
                self.assertIn("qemu-xhci,id=xhci", args)
                self.assertNotIn("p2=4", joined)
                self.assertNotIn("p3=0", joined)
                self.assertNotIn("detect-zeroes=unmap", joined)
                self.assertNotIn("l2-cache-size=", joined)

                # Keep the verified safe flags.
                self.assertIn("q35,vmport=off", args)
                self.assertIn("-nodefaults", args)
                self.assertIn("-no-user-config", args)
                self.assertIn("vmware-svga,vgamem_mb=16", args)
                mac_hdd = [a for a in args if a.startswith("id=MacHDD,")]
                self.assertEqual(len(mac_hdd), 1)
                self.assertIn("discard=unmap", mac_hdd[0])
                if mode == "run":
                    self.assertNotIn("cache=unsafe", mac_hdd[0])
                else:
                    self.assertIn("cache=unsafe", mac_hdd[0])
                self.assertIn("nvme,id=nvme0,serial=imessage-box", args)

                vnc_idx = args.index("-vnc")
                if mode == "run":
                    self.assertEqual(args[vnc_idx + 1], "none,password=on")
                else:
                    self.assertEqual(args[vnc_idx + 1], "127.0.0.1:10,password=on")

    def test_firstboot_disables_audio_spin_and_keeps_imessage_daemons(self):
        """Without audio hardware, AirPlayXPCHelper + coreaudiod peg 2 vCPUs at ~200% CPU."""
        src = read_repo_file("guest", "firstboot.sh")
        m = re.search(r'if \[ "\$\{TRIM_GUEST:-1\}" = 1 \]; then(.*?)\nfi\n', src, re.S)
        self.assertIsNotNone(m, "TRIM_GUEST block not found in guest/firstboot.sh")
        trim_block = m.group(1)

        self.assertIn("com.apple.AirPlayXPCHelper", trim_block)
        self.assertIn("com.apple.audio.coreaudiod", trim_block)
        self.assertIn("com.apple.ContextStoreAgent", trim_block)
        self.assertIn("com.apple.AirPlayUIAgent", trim_block)

        # Never disable iMessage / Apple ID / TCC core services.
        protected = [
            "com.apple.imagent",
            "com.apple.imtransferagent",
            "com.apple.identityservicesd",
            "com.apple.apsd",
            "com.apple.cloudd",
            "com.apple.accountsd",
            "com.apple.akd",
            "com.apple.securityd",
            "com.apple.tccd",
        ]
        for svc in protected:
            self.assertNotIn(svc, trim_block, f"protected daemon {svc} must never be disabled")

    def test_install_sets_world_readable_systemd_and_modprobe_files(self):
        """umask 077 must not leave /etc/systemd/system/*.service or modprobe.d conf as 0600."""
        src = read_repo_file("install.sh")
        self.assertIn('chmod 644 "$unit"', src)
        self.assertIn("chmod 644 /etc/modprobe.d/imessage-box-kvm.conf", src)

    def test_snapshot_checks_dynamic_compression_headroom(self):
        """Compressing a ~27 GB disk into a ~21 GB zstd base needs > disk_gb free, not a fixed 12 GB."""
        src = read_repo_file("install.sh")
        self.assertNotIn("free_gb >= 12", src)
        self.assertIn("need_compress_gb=$(( disk_gb + 2 ))", src)
        self.assertIn("mv -f disk.qcow2.new disk.qcow2", src)

    def test_install_check_is_read_only_and_works_without_box_conf(self):
        parent = pick_temp_parent(46)
        with tempfile.TemporaryDirectory(dir=parent) as d:
            state_dir = os.path.join(d, "fresh-state")
            env = os.environ.copy()
            env["BOX_CONF"] = os.path.join(d, "no-box.conf")
            env["STATE_DIR"] = state_dir
            # Use high unallocated ports so this test never collides with a running VM.
            env["BB_PORT"] = "41234"
            env["VNC_PORT"] = "5988"
            env["SSH_PORT"] = "42222"
            env["PROV_PORT"] = "48767"
            res = subprocess.run(
                [os.path.join(REPO, "install.sh"), "--check"],
                env=env,
                capture_output=True,
                text=True,
            )
            combined = res.stdout + res.stderr
            # --check must never create STATE_DIR or logs.
            self.assertFalse(os.path.exists(state_dir), f"--check created {state_dir}")
            self.assertIn("config: defaults", combined)
            self.assertIn("box.conf.example", combined)
            if parent is not None and os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK):
                self.assertEqual(res.returncode, 0, f"--check failed unexpectedly:\n{combined}")
                self.assertIn("peak ~32 GB", combined)
                self.assertIn("~11 GB final", combined)

    def test_install_check_catches_invalid_config_and_busy_port(self):
        with tempfile.TemporaryDirectory() as d, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            busy_port = s.getsockname()[1]

            conf = os.path.join(d, "bad.conf")
            state_dir = os.path.join(d, "state")
            with open(conf, "w") as f:
                f.write(
                    f"STATE_DIR={state_dir}\n"
                    f"BIND_ADDR=127.0.0.1\n"
                    f"BB_PORT={busy_port}\n"
                    f"VNC_PORT=6500\n"
                    f"SSH_PORT=42223\n"
                    f"PROV_PORT=48768\n"
                    f"DISK_BUS=ide\n"
                    f"VNC_MODE=bogus\n"
                    f"SIP=maybe\n"
                    f"RAM_MB=1024\n"
                )
            res = subprocess.run(
                [os.path.join(REPO, "install.sh"), "--check"],
                env={**os.environ, "BOX_CONF": conf},
                capture_output=True,
                text=True,
            )
            combined = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(os.path.exists(state_dir))
            self.assertIn(f"127.0.0.1:{busy_port} is already in use", combined)
            self.assertIn("BB_PORT", combined)
            self.assertIn("VNC_PORT must be 5900-5999", combined)
            self.assertIn("DISK_BUS must be sata or nvme", combined)
            self.assertIn("VNC_MODE must be ondemand or always", combined)
            self.assertIn("SIP must be off or on", combined)
            self.assertIn("RAM_MB must be >= 2048", combined)

    def test_install_check_rejects_unassigned_bind_addr(self):
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "bind.conf")
            state_dir = os.path.join(d, "state")
            with open(conf, "w") as f:
                f.write(
                    f"STATE_DIR={state_dir}\n"
                    "BIND_ADDR=203.0.113.99\n"
                    "BB_PORT=41236\n"
                    "VNC_PORT=5991\n"
                    "SSH_PORT=42225\n"
                    "PROV_PORT=48770\n"
                )
            res = subprocess.run(
                [os.path.join(REPO, "install.sh"), "--check"],
                env={**os.environ, "BOX_CONF": conf},
                capture_output=True,
                text=True,
            )
            combined = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("BIND_ADDR 203.0.113.99 is not on any local interface", combined)

    def test_signin_help_and_unknown_option(self):
        res_help = subprocess.run(
            [os.path.join(REPO, "signin.sh"), "--help"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_help.returncode, 0)
        self.assertIn("./signin.sh", res_help.stdout)

        res_bad = subprocess.run(
            [os.path.join(REPO, "signin.sh"), "--bogus"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn("unknown option", res_bad.stderr)

    def test_install_recovery_and_lock_ergonomics(self):
        install_src = read_repo_file("install.sh")
        vm_src = read_repo_file("vm.sh")
        self.assertIn('flock -n 9 || die "another ./install.sh is already running', install_src)
        self.assertIn("vm_kill 15", install_src)
        self.assertIn("rm -f \"$VMD\"/oc.*.raw \"$VMD/base.qcow2.tmp\" \"$VMD/disk.qcow2.new\"", install_src)
        self.assertIn("trap 'rm -f \"$VMD/disk.compact.qcow2\"' EXIT", vm_src)
        self.assertIn("compact needs at least", vm_src)

    def test_install_dry_run_is_read_only_and_renders_unit(self):
        if not (os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)):
            self.skipTest("/dev/kvm not accessible")
        parent = pick_temp_parent(46)
        with tempfile.TemporaryDirectory(dir=parent) as d:
            state_dir = os.path.join(d, "dry-state")
            env = {
                **os.environ,
                "BOX_CONF": os.path.join(d, "no-box.conf"),
                "STATE_DIR": state_dir,
                "BB_PORT": "41235",
                "VNC_PORT": "5989",
                "SSH_PORT": "42224",
                "PROV_PORT": "48769",
            }
            if parent is None:
                env["FORCE"] = "1"
            res = subprocess.run(
                [os.path.join(REPO, "install.sh"), "--dry-run"],
                env=env,
                capture_output=True,
                text=True,
            )
            combined = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, combined)
            self.assertFalse(os.path.exists(state_dir), f"--dry-run created {state_dir}")
            self.assertIn("MemoryHigh=", combined)
            self.assertIn("MemoryMax=", combined)
            self.assertIn("CPUQuota=", combined)
            self.assertIn("OOMScoreAdjust=", combined)

    def test_install_lean_bind_and_private_api_flags_are_read_only(self):
        if not (os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)):
            self.skipTest("/dev/kvm not accessible")
        parent = pick_temp_parent(46)
        with tempfile.TemporaryDirectory(dir=parent) as d:
            box_conf = os.path.join(d, "new-box.conf")
            state_dir = os.path.join(d, "lean-state")
            env = {
                **os.environ,
                "BOX_CONF": box_conf,
                "STATE_DIR": state_dir,
                "BB_PORT": "41237",
                "VNC_PORT": "5992",
                "SSH_PORT": "42226",
                "PROV_PORT": "48771",
            }
            if parent is None:
                env["FORCE"] = "1"
            res = subprocess.run(
                [
                    os.path.join(REPO, "install.sh"),
                    "--dry-run",
                    "--lean",
                    "--bind",
                    "loopback",
                    "--no-private-api",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            combined = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, combined)
            self.assertFalse(os.path.exists(box_conf), "--dry-run must not write box.conf")
            self.assertFalse(os.path.exists(state_dir), "--dry-run must not create state dir")
            self.assertIn("RAM_MB=3072", combined)
            self.assertIn("BIND_ADDR=127.0.0.1", combined)
            self.assertIn("PRIVATE_API=0", combined)
            self.assertIn("MemoryHigh=3584M", combined)
            self.assertIn("MemoryMax=4096M", combined)
            self.assertIn("CPUQuota=150%", combined)

    def test_firstboot_wires_private_api_when_sip_off(self):
        src = read_repo_file("guest", "firstboot.sh")
        self.assertIn("DisableLibraryValidation -bool true", src)
        self.assertIn("set_cfg private_api_mode process-dylib", src)
        self.assertIn("set_cfg enable_private_api 1", src)
        self.assertIn('if [ "${PRIVATE_API:-1}" = 1 ] && csrutil status | grep -q disabled; then', src)

    def test_vm_apply_config_dry_run_renders_unit(self):
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "box.conf")
            with open(conf, "w") as f:
                f.write("RAM_MB=3072\nMEM_HIGH_MB=3584\nMEM_MAX_MB=4096\nCPU_QUOTA=150%\n")
            res = subprocess.run(
                [os.path.join(REPO, "vm.sh"), "apply-config", "--dry-run"],
                env={**os.environ, "BOX_CONF": conf},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("MemoryHigh=3584M", res.stdout)
            self.assertIn("MemoryMax=4096M", res.stdout)
            self.assertIn("CPUQuota=150%", res.stdout)
            self.assertIn(f"Environment=BOX_CONF={conf}", res.stdout)

    def test_uninstall_help(self):
        res = subprocess.run(
            [os.path.join(REPO, "uninstall.sh"), "--help"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("./uninstall.sh", res.stdout)

    def test_sip_on_with_private_api_warns(self):
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "sip.conf")
            with open(conf, "w") as f:
                f.write(
                    f"STATE_DIR={os.path.join(d, 'state')}\n"
                    "SIP=on\n"
                    "PRIVATE_API=1\n"
                    "BB_PORT=41238\nVNC_PORT=5993\nSSH_PORT=42227\nPROV_PORT=48772\n"
                )
            res = subprocess.run(
                [os.path.join(REPO, "install.sh"), "--check"],
                env={**os.environ, "BOX_CONF": conf},
                capture_output=True,
                text=True,
            )
            combined = res.stdout + res.stderr
            self.assertIn("PRIVATE_API=1 requires SIP=off", combined)

    def test_install_optimizations_present(self):
        install_src = read_repo_file("install.sh")
        firstboot_src = read_repo_file("guest", "firstboot.sh")
        self.assertIn("qemu-img convert -m 16 -c -o compression_type=zstd", install_src)
        self.assertIn("DEBIAN_FRONTEND=noninteractive", install_src)
        self.assertNotIn("cp -n ", install_src)
        self.assertIn("pgrep -x loginwindow", firstboot_src)


if __name__ == "__main__":
    unittest.main()
