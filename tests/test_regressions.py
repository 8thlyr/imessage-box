#!/usr/bin/env python3
"""Regression tests guarding against failures seen in real imessage-box installs."""
import glob
import fcntl
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request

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
    def test_provision_files_and_events(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "serve")
            os.mkdir(root)
            events = os.path.join(d, "events")
            archive = os.path.join(d, "archive")
            payload = bytes(range(256)) * 4097
            with open(archive, "wb") as f:
                f.write(payload)
            os.symlink(archive, os.path.join(root, "bluebubbles.zip"))
            with open(events, "w") as f:
                f.write("previous stage1-done\n")
            server = subprocess.Popen(
                ["python3", os.path.join(REPO, "lib", "boxctl.py"), "serve", root, "0", "token", events],
                stdout=subprocess.PIPE, text=True,
            )
            try:
                address = server.stdout.readline().strip().split()[-1]
                url = f"http://{address}/token"
                with urllib.request.urlopen(url + "/f/bluebubbles.zip", timeout=3) as response:
                    self.assertEqual(response.read(), payload)
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(f"http://{address}/wrong/f/bluebubbles.zip", timeout=3)
                with denied.exception as error:
                    self.assertEqual(error.code, 404)

                def wait_event():
                    return subprocess.run(
                        ["bash", "-c", '. ./lib/common.sh; EVENTS="$1"; wait_event stage1-done 0 1 stage1-error',
                         "_", events], cwd=REPO, env={**os.environ, "BOX_CONF": os.devnull},
                        capture_output=True, text=True,
                    )

                self.assertEqual(wait_event().returncode, 1)
                for event, expected in [("stage1-error", 2), ("stage1-done", 0)]:
                    with urllib.request.urlopen(url + "/report?s=" + event, timeout=3) as response:
                        self.assertEqual(response.read(), b"ok\n")
                    result = wait_event()
                    self.assertEqual(result.returncode, expected, result.stderr)
            finally:
                server.terminate()
                server.wait(timeout=3)
                server.stdout.close()

    def test_download_resume_rejected_or_already_complete(self):
        src = read_repo_file("install.sh")
        fetch = src[src.index("fetch() {"):src.index("downloads() {")]
        script = r"""
set -euo pipefail
. ./lib/common.sh
curl() {
    if [[ " $* " == *" -C - "* ]]; then
        echo 416
        return 22
    fi
    printf verified > "$out.part"
}
""" + fetch + r"""
sha="$(printf verified | sha256sum | cut -d' ' -f1)"
printf partial > "$1.part"
fetch mirror "$1" "$sha"
curl() { echo 'unexpected network request' >&2; return 1; }
mv "$1" "$1.part"
fetch mirror "$1" "$sha"
"""
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "archive")
            subprocess.run(["bash", "-c", script, "_", target], cwd=REPO, check=True, capture_output=True,
                           env={**os.environ, "BOX_CONF": os.devnull, "DRY_RUN": "0"})
            with open(target, "rb") as f:
                self.assertEqual(f.read(), b"verified")

    def test_local_address_on_many_interfaces(self):
        script = r"""
set -euo pipefail
. ./lib/common.sh
ip() {
    echo '1: tun0 inet 10.1.1.2 peer 10.1.1.1/32'
    awk 'BEGIN {for (i=2;i<10000;i++) print i ": eth0 inet 10.1.1.10/24"}'
}
bind_addr_assigned 10.1.1.2
if bind_addr_assigned 10.1.1.1; then exit 1; fi
"""
        subprocess.run(["bash", "-c", script], cwd=REPO, check=True,
                       env={**os.environ, "BOX_CONF": os.devnull})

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
            conf = os.path.join(d, "box 100%.conf")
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
            self.assertIn(f'Environment="BOX_CONF={conf.replace("%", "%%")}"', res.stdout)

    def test_many_listeners_and_scoped_address(self):
        script = r"""
set -euo pipefail
. ./lib/common.sh
ss() {
    echo 'LISTEN 0 128 100.64.0.1%tailscale0:1234 0.0.0.0:*'
    awk 'BEGIN {for (i=1;i<=5000;i++) print "LISTEN 0 128 192.0.2.42:1234 0.0.0.0:*"}'
}
if port_free 100.64.0.1 1234 || port_free 0.0.0.0 1234; then exit 1; fi
port_free 100.64.0.2 1234
"""
        subprocess.run(["bash", "-c", script], cwd=REPO, check=True,
                       env={**os.environ, "BOX_CONF": os.devnull})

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

    def test_status_and_private_api_handle_malformed_server_info(self):
        """Empty, 500 HTML, or malformed /server/info responses must not produce Python tracebacks."""
        state = {"status": 200, "body": b""}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/api/v1/ping":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"message":"pong"}')
                elif parsed.path == "/api/v1/server/info":
                    self.send_response(state["status"])
                    self.end_headers()
                    self.wfile.write(state["body"])
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as d:
                sec = os.path.join(d, "state", "secrets")
                os.makedirs(sec)
                with open(os.path.join(sec, "bluebubbles-password"), "w") as f:
                    f.write("testpw")
                env = {
                    **os.environ,
                    "BOX_CONF": os.path.join(d, "no-box.conf"),
                    "STATE_DIR": os.path.join(d, "state"),
                    "VM_NAME": "imessage-box-offline-test",
                    "BIND_ADDR": "127.0.0.1",
                    "BB_PORT": str(port),
                }

                # Prepare a harness for vm.sh cmd_private_api with vm_running mocked to true.
                vm_src = read_repo_file("vm.sh")
                body = vm_src.split('case "${1:-}" in')[0]
                vm_harness = os.path.join(d, "vm_harness.sh")
                with open(vm_harness, "w") as f:
                    f.write(body.replace('"$(dirname "$0")/lib/common.sh"', f'"{REPO}/lib/common.sh"'))
                    f.write("\nvm_running() { return 0; }\ncmd_private_api status\n")

                bad_cases = [
                    (200, b""),
                    (500, b"<html><body>Internal Server Error</body></html>"),
                    (200, b"not-json"),
                    (200, b'{"data": null}'),
                    (200, b"[]"),
                ]
                for code, payload in bad_cases:
                    state["status"] = code
                    state["body"] = payload

                    res = subprocess.run(
                        [os.path.join(REPO, "status.sh")],
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    combined = res.stdout + res.stderr
                    self.assertEqual(res.returncode, 1, combined)
                    self.assertNotIn("Traceback", combined)
                    self.assertIn("server/info unavailable", res.stdout)

                    res_vm = subprocess.run(
                        ["bash", vm_harness],
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    combined_vm = res_vm.stdout + res_vm.stderr
                    self.assertEqual(res_vm.returncode, 1, combined_vm)
                    self.assertNotIn("Traceback", combined_vm)
                    self.assertIn("server/info unavailable", res_vm.stdout)

                # Valid response still parses cleanly.
                state["status"] = 200
                state["body"] = json.dumps({
                    "data": {
                        "server_version": "1.9.12",
                        "os_version": "13.6",
                        "proxy_service": "dynamic-dns",
                        "private_api": True,
                        "helper_connected": True,
                        "detected_imessage": "test@example.com",
                    }
                }).encode()
                res_ok = subprocess.run(
                    [os.path.join(REPO, "status.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertNotIn("Traceback", res_ok.stdout + res_ok.stderr)
                self.assertIn("server 1.9.12 on macOS 13.6", res_ok.stdout)
                self.assertIn("signed in as test@example.com", res_ok.stdout)

                # A running VM should report lifetime CPU in fast mode, not a live sample.
                vmd = os.path.join(env["STATE_DIR"], "vm")
                os.makedirs(vmd)
                with subprocess.Popen(["bash", "-c", "read -r _", "-name", env["VM_NAME"]],
                                      stdin=subprocess.PIPE) as vm:
                    with open(os.path.join(vmd, "qemu.pid"), "w") as f:
                        f.write(str(vm.pid))
                    for args, average in [([], False), (["--fast"], True)]:
                        status = subprocess.run(
                            [os.path.join(REPO, "status.sh"), *args],
                            env={**env, "STATUS_CPU_SAMPLE_S": "0.05"}, capture_output=True, text=True,
                        )
                        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
                        self.assertEqual("ps avg" in status.stdout, average)
                        self.assertIn("signed in as test@example.com", status.stdout)

                res_vm_ok = subprocess.run(
                    ["bash", vm_harness],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res_vm_ok.returncode, 0, res_vm_ok.stderr)
                self.assertIn("Private API: on (helper connected)", res_vm_ok.stdout)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_firstboot_done_reports_signal_and_bb_down_does_not_touch_done(self):
        """firstboot.sh must report firstboot-done if .done exists, and never touch .done when bb=down."""
        reports = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path.endswith("/report"):
                    reports.append((qs.get("s", [""])[0], qs.get("m", [""])[0]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as d:
                box_dir = os.path.join(d, "imessage-box")
                os.makedirs(box_dir)
                plist = os.path.join(d, "com.imessagebox.firstboot.plist")
                bb_zip = os.path.join(box_dir, "bluebubbles.zip")
                done_file = os.path.join(box_dir, ".done")
                with open(os.path.join(box_dir, "box.env"), "w") as f:
                    f.write(f"REPORT_URL='http://127.0.0.1:{port}/tok'\n")
                for p in (plist, bb_zip, done_file):
                    with open(p, "w") as f:
                        f.write("placeholder")

                # 1. Existing .done must still send firstboot-done and clean up plist/zip.
                res = subprocess.run(
                    ["bash", os.path.join(REPO, "guest", "firstboot.sh")],
                    env={
                        **os.environ,
                        "IMESSAGE_BOX_DIR": box_dir,
                        "FIRSTBOOT_PLIST": plist,
                        "FIRSTBOOT_NET_TRIES": "2",
                        "FIRSTBOOT_NET_SLEEP": "0",
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                steps = [s for s, _ in reports]
                self.assertIn("firstboot-done", steps)
                self.assertFalse(os.path.exists(plist))
                self.assertFalse(os.path.exists(bb_zip))

                # 2. Tail of firstboot.sh: bb=down must NOT touch .done or remove plist, and must report firstboot-error.
                src = read_repo_file("guest", "firstboot.sh")
                marker = "# --- start BlueBubbles and check it answers"
                self.assertIn(marker, src)
                tail_block = src.split(marker, 1)[1]
                header_block = src.split("if [ -f \"$L/.done\" ]; then", 1)[0]

                os.remove(done_file)
                for p in (plist, bb_zip):
                    with open(p, "w") as f:
                        f.write("placeholder")
                pwfile = os.path.join(d, "bb.pw")
                with open(pwfile, "w") as f:
                    f.write("pw")

                def run_tail(ping_ok):
                    reports.clear()
                    harness = os.path.join(d, "tail.sh")
                    curl_mock = (
                        'curl() {\n'
                        '  case "$*" in\n'
                        '    *"/api/v1/ping"*) ' + ('echo pong; return 0' if ping_ok else 'return 7') + ' ;;\n'
                        '    *) command curl "$@" ;;\n'
                        '  esac\n'
                        '}\n'
                    )
                    with open(harness, "w") as f:
                        f.write(header_block)
                        f.write(curl_mock)
                        f.write("au() { :; }\npgrep() { return 1; }\nsleep() { :; }\n")
                        f.write(f'APP="/Applications/BlueBubbles.app"\nPWFILE="{pwfile}"\n')
                        f.write(tail_block)
                    return subprocess.run(
                        ["bash", harness],
                        env={
                            **os.environ,
                            "IMESSAGE_BOX_DIR": box_dir,
                            "FIRSTBOOT_PLIST": plist,
                        },
                        capture_output=True,
                        text=True,
                    )

                res_down = run_tail(ping_ok=False)
                self.assertEqual(res_down.returncode, 1, res_down.stdout + res_down.stderr)
                self.assertFalse(os.path.exists(done_file), ".done must not be touched when bb=down")
                self.assertTrue(os.path.exists(plist), "plist must stay intact so retry can run")
                steps_down = [s for s, _ in reports]
                self.assertIn("firstboot-error", steps_down)
                self.assertNotIn("firstboot-done", steps_down)

                # 3. Retry after bb comes up touches .done, removes plist/zip, and reports firstboot-done.
                res_up = run_tail(ping_ok=True)
                self.assertEqual(res_up.returncode, 0, res_up.stdout + res_up.stderr)
                self.assertTrue(os.path.exists(done_file))
                self.assertFalse(os.path.exists(plist))
                self.assertFalse(os.path.exists(bb_zip))
                steps_up = [s for s, _ in reports]
                self.assertIn("firstboot-done", steps_up)
                self.assertNotIn("firstboot-error", steps_up)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_vm_compact_restores_service_on_failure_and_cleans_temp_image(self):
        """If qemu-img convert or check fails during compact, the stopped service must be restarted."""
        parent = pick_temp_parent(2)
        with tempfile.TemporaryDirectory(dir=parent) as d:
            state_dir = os.path.join(d, "state")
            vmd = os.path.join(state_dir, "vm")
            mock_bin = os.path.join(d, "bin")
            os.makedirs(vmd)
            os.makedirs(mock_bin)
            disk = os.path.join(vmd, "disk.qcow2")
            compact_tmp = os.path.join(vmd, "disk.compact.qcow2")
            log_file = os.path.join(d, "systemctl.log")

            def write_exe(name, content):
                path = os.path.join(mock_bin, name)
                with open(path, "w") as f:
                    f.write("#!/usr/bin/env bash\n" + content)
                os.chmod(path, 0o755)

            write_exe("sudo", 'exec "$@"\n')
            write_exe(
                "systemctl",
                f'if [[ "$1" == "is-active" ]]; then\n'
                f'  [[ "${{MOCK_SVC_ACTIVE:-1}}" == 1 ]] && exit 0 || exit 3\n'
                f'fi\n'
                f'echo "$*" >> "{log_file}"\n'
                f'exit 0\n',
            )
            write_exe(
                "qemu-img",
                'case "$1" in\n'
                '  info) echo \'{"backing-filename": "base.qcow2"}\' ;;\n'
                '  convert)\n'
                '    out="${@: -1}"\n'
                '    echo "partial-compact" > "$out"\n'
                '    [[ "${MOCK_FAIL:-}" == convert ]] && exit 1\n'
                '    exit 0\n'
                '    ;;\n'
                '  check)\n'
                '    [[ "${MOCK_FAIL:-}" == check ]] && exit 1\n'
                '    exit 0\n'
                '    ;;\n'
                'esac\n',
            )

            base_env = {
                **os.environ,
                "PATH": f"{mock_bin}:{os.environ['PATH']}",
                "BOX_CONF": os.path.join(d, "no-box.conf"),
                "STATE_DIR": state_dir,
                "VM_NAME": "imessage-box-compact-test",
            }

            # Offline disk operations cannot overlap a backup or another startup.
            with open(disk, "w") as f:
                f.write("original-disk")
            with open(os.path.join(state_dir, "install.lock"), "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                res = subprocess.run([os.path.join(REPO, "vm.sh"), "compact"],
                                     env=base_env, capture_output=True, text=True)
                self.assertNotEqual(res.returncode, 0)
                with open(disk) as f:
                    self.assertEqual(f.read(), "original-disk")

            # 1 & 2: Failure during convert or check restarts the previously active service and deletes temp file.
            for fail_stage in ("convert", "check"):
                with open(disk, "w") as f:
                    f.write("original-disk")
                if os.path.exists(log_file):
                    os.remove(log_file)
                res = subprocess.run(
                    [os.path.join(REPO, "vm.sh"), "compact"],
                    env={**base_env, "MOCK_SVC_ACTIVE": "1", "MOCK_FAIL": fail_stage},
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(res.returncode, 0, f"expected compact to fail at {fail_stage}")
                self.assertFalse(os.path.exists(compact_tmp), f"temp image left behind after {fail_stage} failure")
                with open(disk) as f:
                    self.assertEqual(f.read(), "original-disk")
                with open(log_file) as f:
                    actions = f.read().splitlines()
                self.assertEqual(
                    actions,
                    ["stop imessage-box-compact-test.service", "start imessage-box-compact-test.service"],
                    f"service not restored after {fail_stage} failure: {actions}",
                )

            # 3: If service/VM was not running beforehand, failure must NOT start it.
            if os.path.exists(log_file):
                os.remove(log_file)
            res_stopped = subprocess.run(
                [os.path.join(REPO, "vm.sh"), "compact"],
                env={**base_env, "MOCK_SVC_ACTIVE": "0", "MOCK_FAIL": "convert"},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_stopped.returncode, 0)
            self.assertFalse(os.path.exists(compact_tmp))
            self.assertFalse(os.path.exists(log_file), "must not start a service that was already stopped")

            # 4: Happy path replaces disk and restarts the service exactly once.
            if os.path.exists(log_file):
                os.remove(log_file)
            res_ok = subprocess.run(
                [os.path.join(REPO, "vm.sh"), "compact"],
                env={**base_env, "MOCK_SVC_ACTIVE": "1", "MOCK_FAIL": ""},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
            self.assertFalse(os.path.exists(compact_tmp))
            with open(disk) as f:
                self.assertEqual(f.read().strip(), "partial-compact")
            with open(log_file) as f:
                self.assertEqual(
                    f.read().splitlines(),
                    ["stop imessage-box-compact-test.service", "start imessage-box-compact-test.service"],
                )

    def test_install_and_apply_config_refuse_root_by_default(self):
        """Running install.sh or vm.sh apply-config as root must fail before creating root-owned state."""
        if not shutil.which("unshare"):
            self.skipTest("unshare not available")
        probe = subprocess.run(["unshare", "-r", "true"], capture_output=True)
        if probe.returncode != 0:
            self.skipTest("unshare -r not permitted in this environment")

        with tempfile.TemporaryDirectory() as d:
            state_dir = os.path.join(d, "root-state")
            env = {
                **os.environ,
                "BOX_CONF": os.path.join(d, "no-box.conf"),
                "STATE_DIR": state_dir,
            }
            env.pop("SUDO_USER", None)
            env.pop("ALLOW_ROOT", None)

            # Direct root invocation is refused and does not create STATE_DIR.
            res = subprocess.run(
                ["unshare", "-r", os.path.join(REPO, "install.sh"), "--check"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("do not run ./install.sh as root", res.stderr)
            self.assertIn("ALLOW_ROOT=1", res.stderr)
            self.assertFalse(os.path.exists(state_dir))

            # sudo invocation names SUDO_USER.
            res_sudo = subprocess.run(
                ["unshare", "-r", os.path.join(REPO, "install.sh"), "--check"],
                env={**env, "SUDO_USER": "alice"},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_sudo.returncode, 0)
            self.assertIn("with sudo", res_sudo.stderr)
            self.assertIn("alice", res_sudo.stderr)
            self.assertFalse(os.path.exists(state_dir))

            # --help still works as root.
            res_help = subprocess.run(
                ["unshare", "-r", os.path.join(REPO, "install.sh"), "--help"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_help.returncode, 0)

            # vm.sh apply-config also refuses root unless ALLOW_ROOT=1.
            res_apply = subprocess.run(
                ["unshare", "-r", os.path.join(REPO, "vm.sh"), "apply-config", "--dry-run"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_apply.returncode, 0)
            self.assertIn("do not run ./vm.sh apply-config as root", res_apply.stderr)

            res_allow = subprocess.run(
                ["unshare", "-r", os.path.join(REPO, "vm.sh"), "apply-config", "--dry-run"],
                env={**env, "ALLOW_ROOT": "1"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_allow.returncode, 0, res_allow.stderr)


if __name__ == "__main__":
    unittest.main()
