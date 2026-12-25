#!/usr/bin/env python3
"""Behavioral regression tests for install.sh preflight, config persistence, and serve env safety."""
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_SH = os.path.join(REPO, "install.sh")


def write_file(path, text, executable=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if executable:
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def make_sysroot_install(root):
    """Return a temp copy of install.sh that honors IMESSAGE_BOX_SYSROOT in non-check modes too."""
    with open(INSTALL_SH, encoding="utf-8") as f:
        src = f.read()
    src = src.replace('"$(dirname "$0")/lib/common.sh"', f'"{REPO}/lib/common.sh"', 1)
    marker = 'if [[ "$MODE" == check ]]; then sysroot="${IMESSAGE_BOX_SYSROOT:-}"; fi'
    if marker not in src:
        raise AssertionError("expected IMESSAGE_BOX_SYSROOT line in install.sh")
    src = src.replace(marker, 'sysroot="${IMESSAGE_BOX_SYSROOT:-}"', 1)
    path = os.path.join(root, "install-sysroot.sh")
    write_file(path, src, executable=True)
    return path


def make_env(root, *, cpuinfo=None, kvm_dev=True, qemu_ok=True, extra_bins=None,
             stub_ss=True, conf_text=None):
    home = os.path.join(root, "home")
    state = os.path.join(root, "state")
    cache = os.path.join(root, "cache")
    conf = os.path.join(root, "box.conf")
    sysroot = os.path.join(root, "sysroot")
    bin_dir = os.path.join(root, "bin")
    os.makedirs(home, exist_ok=True)
    os.makedirs(bin_dir, exist_ok=True)

    if cpuinfo is None:
        cpuinfo = "vendor_id\t: GenuineIntel\nmodel name\t: Test CPU\nflags\t\t: vmx avx2\n"
    write_file(os.path.join(sysroot, "proc/cpuinfo"), cpuinfo)
    write_file(os.path.join(sysroot, "proc/meminfo"), "MemAvailable:    8388608 kB\n")
    write_file(os.path.join(sysroot, "etc/os-release"), 'PRETTY_NAME="Debian GNU/Linux 12"\n')
    if kvm_dev:
        write_file(os.path.join(sysroot, "dev/kvm"), "")

    write_file(
        os.path.join(bin_dir, "systemd-detect-virt"),
        "#!/usr/bin/env bash\necho none; exit 1\n",
        executable=True,
    )
    write_file(
        os.path.join(bin_dir, "df"),
        "#!/usr/bin/env bash\n"
        "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
        "echo '/dev/vda1 104857600 10485760 94371840 10% /'\n",
        executable=True,
    )
    if qemu_ok is True:
        write_file(
            os.path.join(bin_dir, "qemu-system-x86_64"),
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "-device" ]]; then\n'
            '  echo \'name "isa-applesmc"\'\n'
            '  echo \'name "vmware-svga"\'\n'
            '  echo \'name "nvme"\'\n'
            'else\n'
            '  echo "QEMU emulator version 8.2.2"\n'
            'fi\n',
            executable=True,
        )
    elif qemu_ok is False:
        write_file(
            os.path.join(bin_dir, "qemu-system-x86_64"),
            "#!/usr/bin/env bash\necho 'libfoo.so: missing' >&2; exit 127\n",
            executable=True,
        )
    write_file(os.path.join(bin_dir, "qemu-img"), "#!/usr/bin/env bash\nexit 0\n", executable=True)
    write_file(os.path.join(bin_dir, "mcopy"), "#!/usr/bin/env bash\nexit 0\n", executable=True)
    if stub_ss:
        write_file(os.path.join(bin_dir, "ss"), "#!/usr/bin/env bash\nexit 0\n", executable=True)
    write_file(os.path.join(bin_dir, "sudo"), "#!/usr/bin/env bash\nexit 77\n", executable=True)

    if extra_bins:
        for name, script in extra_bins.items():
            target = os.path.join(bin_dir, name)
            if os.path.islink(target) or os.path.exists(target):
                os.unlink(target)
            write_file(target, script, executable=True)

    if conf_text is not None:
        write_file(conf, conf_text)

    env = {
        **os.environ,
        "HOME": home,
        "BOX_CONF": conf,
        "STATE_DIR": state,
        "CACHE_DIR": cache,
        "VM_NAME": "imtest-setup",
        "IMESSAGE_BOX_SYSROOT": sysroot,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "BB_PORT": "19234",
        "VNC_PORT": "5988",
        "SSH_PORT": "19222",
        "PROV_PORT": "19767",
    }
    return env, conf, state, cache, bin_dir


class TestSetup(unittest.TestCase):
    def run_cmd(self, cmd, env):
        return subprocess.run(cmd, env=env, capture_output=True, text=True)

    def test_preflight_handles_minimal_cpuinfo_broken_qemu_and_missing_tz(self):
        with tempfile.TemporaryDirectory() as d:
            # Missing model name and missing box.conf should still pass --check read-only
            env, _, state, _, _ = make_env(
                d,
                cpuinfo="vendor_id\t: GenuineIntel\nflags\t\t: vmx avx2\n",
                extra_bins={
                    "timedatectl": "#!/usr/bin/env bash\nexit 1\n",
                    "readlink": "#!/usr/bin/env bash\nexit 1\n",
                },
            )
            r = self.run_cmd([INSTALL_SH, "--check", "--no-service"], env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("CPU: unknown", r.stderr)
            self.assertIn("config: defaults", r.stderr)
            self.assertFalse(os.path.exists(state))

        with tempfile.TemporaryDirectory() as d:
            # Missing flags line must produce a clear virtualization error, not silent exit
            env, *_ = make_env(d, cpuinfo="vendor_id\t: GenuineIntel\nmodel name\t: Bare CPU\n")
            r = self.run_cmd([INSTALL_SH, "--check", "--no-service"], env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("VT-x or AMD-V", r.stderr)

        with tempfile.TemporaryDirectory() as d:
            # Broken qemu-system-x86_64 must warn clearly instead of aborting silently
            env, *_ = make_env(d, qemu_ok=False)
            r = self.run_cmd([INSTALL_SH, "--check", "--no-service"], env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("qemu-system-x86_64 failed to run", r.stderr)

    def test_preflight_validates_config_busy_port_bind_and_sip_warning(self):
        # One pass covers busy port + invalid enum/range/port/bind config values
        with tempfile.TemporaryDirectory() as d, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            busy_port = s.getsockname()[1]
            conf_text = (
                "BIND_ADDR=203.0.113.99\n"
                f"SSH_PORT={busy_port}\n"
                "VNC_PORT=6500\n"
                "BB_PORT=abc\n"
                "PROV_PORT=0\n"
                "CPUS=0\n"
                "RAM_MB=1024\n"
                "DISK_GB=64G\n"
                "DISK_BUS=ide\n"
                "VNC_MODE=bogus\n"
                "SIP=maybe\n"
                "PRIVATE_API=9\n"
            )
            env, _, state, _, _ = make_env(d, stub_ss=False, conf_text=conf_text)
            r = self.run_cmd([INSTALL_SH, "--check", "--no-service"], env)
            combined = r.stdout + r.stderr
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(os.path.exists(state))
            for expected in (
                "BIND_ADDR 203.0.113.99 is not on any local interface",
                f"127.0.0.1:{busy_port} is already in use",
                "VNC_PORT must be 5900-5999",
                "BB_PORT must be 1-65535",
                "PROV_PORT must be 1-65535",
                "CPUS must be >= 1",
                "RAM_MB must be >= 2048",
                "DISK_GB must be a positive integer",
                "DISK_BUS must be sata or nvme",
                "VNC_MODE must be ondemand or always",
                "SIP must be off or on",
                "PRIVATE_API must be 0 or 1",
            ):
                self.assertIn(expected, combined)

        with tempfile.TemporaryDirectory() as d:
            env, *_ = make_env(d, conf_text="SIP=on\nPRIVATE_API=1\n")
            r_sip = self.run_cmd([INSTALL_SH, "--check", "--no-service"], env)
            self.assertEqual(r_sip.returncode, 0, r_sip.stderr)
            self.assertIn("PRIVATE_API=1 requires SIP=off", r_sip.stdout + r_sip.stderr)
            for flag in (["--check", "--bind", ""], ["--check", "--bind="]):
                r = self.run_cmd([INSTALL_SH] + flag, env)
                self.assertNotEqual(r.returncode, 0, f"{flag} unexpectedly passed")
                self.assertIn("--bind requires a value", r.stderr)
        for bad_conf, expect in [
            ("VNC_PORT=abc\n", "VNC_PORT must be 5900-5999"),
            ("SSH_PORT=70000\n", "SSH_PORT must be 1-65535"),
        ]:
            with tempfile.TemporaryDirectory() as d:
                env, *_ = make_env(d, conf_text=bad_conf)
                r = self.run_cmd([INSTALL_SH, "--check", "--no-service"], env)
                self.assertNotEqual(r.returncode, 0, f"{bad_conf} unexpectedly passed")
                self.assertIn(expect, r.stderr)

    def test_dry_run_lean_bind_and_private_api_flags_are_read_only(self):
        with tempfile.TemporaryDirectory() as d:
            inst = make_sysroot_install(d)
            env, conf, state, _, _ = make_env(d)
            r = self.run_cmd([inst, "--dry-run", "--lean", "--bind", "loopback", "--no-private-api"], env)
            combined = r.stdout + r.stderr
            self.assertEqual(r.returncode, 0, combined)
            self.assertFalse(os.path.exists(conf), "--dry-run must not write box.conf")
            self.assertFalse(os.path.exists(state), "--dry-run must not create state dir")
            for expected in ("RAM_MB=3072", "BIND_ADDR=127.0.0.1", "PRIVATE_API=0"):
                self.assertIn(expected, combined)
            if os.path.isdir("/run/systemd/system") and shutil.which("systemctl"):
                for expected in ("MemoryHigh=3584M", "MemoryMax=4096M", "CPUQuota=150%", "OOMScoreAdjust=200"):
                    self.assertIn(expected, combined)

    def test_save_conf_updates_preserves_missing_newline_and_creates_parent_dir(self):
        with tempfile.TemporaryDirectory() as d:
            inst = make_sysroot_install(d)
            nested_conf = os.path.join(d, "nested/dir/box.conf")
            # Stop right after save_conf_updates via fake sudo/git/curl
            env, _, _, _, _ = make_env(
                d,
                extra_bins={
                    "sudo": "#!/usr/bin/env bash\nexit 77\n",
                    "git": "#!/usr/bin/env bash\nexit 77\n",
                    "curl": "#!/usr/bin/env bash\nexit 77\n",
                },
            )
            env["BOX_CONF"] = nested_conf
            # Pre-seed an existing config WITHOUT trailing newline
            write_file(nested_conf, "VM_NAME=imtest-setup")
            self.run_cmd([inst, "--lean", "--bind", "loopback"], env)
            with open(nested_conf, encoding="utf-8") as f:
                lines = f.read().splitlines()
            self.assertIn("VM_NAME=imtest-setup", lines)
            self.assertIn("RAM_MB=3072", lines)
            self.assertIn("BIND_ADDR=127.0.0.1", lines)

            # Brand-new nested parent directory that does not exist yet
            new_conf = os.path.join(d, "brand/new/box.conf")
            env["BOX_CONF"] = new_conf
            self.run_cmd([inst, "--lean", "--bind", "loopback"], env)
            self.assertTrue(os.path.isfile(new_conf))
            with open(new_conf, encoding="utf-8") as f:
                content = f.read()
            self.assertIn("RAM_MB=3072\n", content)
            self.assertIn("BIND_ADDR=127.0.0.1\n", content)


    def test_write_serve_box_env_is_shell_safe(self):
        with open(INSTALL_SH, encoding="utf-8") as f:
            src = f.read()
        m = re.search(r"(?ms)^write_serve\(\) \{.*?^\}\n", src)
        self.assertIsNotNone(m, "write_serve function not found")
        with tempfile.TemporaryDirectory() as d:
            secrets = os.path.join(d, "secrets")
            serve = os.path.join(d, "serve")
            os.makedirs(secrets)
            os.makedirs(serve)
            bbzip = os.path.join(d, "bb.zip")
            write_file(bbzip, "zip")
            pwned = os.path.join(d, "pwned")
            bb_pw = f"bb'pw $(touch {pwned})"
            guest_pw = f"mac'pw $(touch {pwned})"
            server_url = "http://127.0.0.1:1234/it's?a=1&b=2"
            fullname = f"Bob's $(touch {pwned})\nINJECTED=1"
            for name, val in {
                "prov-token": "tok",
                "guest_ssh_ed25519.pub": "ssh-ed25519 AAAA test\n",
                "kcpassword": "kc\n",
                "guest-guid": "11111111-2222-3333-4444-555555555555\n",
                "mac-user-password": guest_pw + "\n",
                "bluebubbles-password": bb_pw + "\n",
            }.items():
                with open(os.path.join(secrets, name), "w", encoding="utf-8") as f:
                    f.write(val)
            harness = os.path.join(d, "ws.sh")
            with open(harness, "w", encoding="utf-8") as f:
                f.write("#!/usr/bin/env bash\nset -euo pipefail\n")
                f.write(f"BOX_DIR={shlex.quote(REPO)}\nSECRETS={shlex.quote(secrets)}\n")
                f.write(f"SERVE={shlex.quote(serve)}\nBB_ZIP={shlex.quote(bbzip)}\n")
                f.write("PROV_PORT=8767\nDISK_BYTES=68719476736\n")
                f.write('VM_NAME="$TEST_VM_NAME"\nGUEST_USER="$TEST_GUEST_USER"\n')
                f.write('GUEST_FULLNAME="$TEST_GUEST_FULLNAME"\nGUEST_TZ="$TEST_GUEST_TZ"\n')
                f.write("TRIM_GUEST=1\nPRIVATE_API=1\n")
                f.write('server_url() { printf \'%s\' "$TEST_SERVER_URL"; }\n')
                f.write(m.group(0))
                f.write("\nwrite_serve 0\n")
            env = {
                **os.environ,
                "TEST_VM_NAME": "O'Brien",
                "TEST_GUEST_USER": "imsg",
                "TEST_GUEST_FULLNAME": fullname,
                "TEST_GUEST_TZ": "Europe/Paris",
                "TEST_SERVER_URL": server_url,
            }
            r = subprocess.run(["bash", harness], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            boxenv = os.path.join(serve, "box.env")
            self.assertTrue(os.path.isfile(boxenv))
            self.assertFalse(os.path.exists(pwned), "box.env must not execute shell metacharacters")
            keys = ["VM_NAME", "GUEST_USER", "GUEST_FULLNAME", "GUEST_TZ", "GUEST_GUID",
                    "GUEST_PASSWORD", "BB_PASSWORD", "SERVER_URL", "REPORT_URL",
                    "DISK_BYTES", "STAGE1_DRYRUN", "TRIM_GUEST", "PRIVATE_API", "INJECTED"]
            py_code = (
                "import json, os; print(json.dumps({k: os.environ.get(k) for k in "
                + json.dumps(keys) + "}))"
            )
            probe = subprocess.run(
                ["bash", "-c", 'set -a; . "$1"; exec "$2" -c "$3"', "_", boxenv, sys.executable, py_code],
                env={"PATH": os.environ.get("PATH", "")}, capture_output=True, text=True,
            )
            self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
            data = json.loads(probe.stdout)
            self.assertEqual(data["VM_NAME"], "O'Brien")
            self.assertEqual(data["GUEST_USER"], "imsg")
            self.assertEqual(data["GUEST_FULLNAME"], fullname)
            self.assertEqual(data["GUEST_TZ"], "Europe/Paris")
            self.assertEqual(data["GUEST_GUID"], "11111111-2222-3333-4444-555555555555")
            self.assertEqual(data["GUEST_PASSWORD"], guest_pw)
            self.assertEqual(data["BB_PASSWORD"], bb_pw)
            self.assertEqual(data["SERVER_URL"], server_url)
            self.assertEqual(data["REPORT_URL"], "http://10.0.2.2:8767/tok")
            self.assertEqual((data["DISK_BYTES"], data["STAGE1_DRYRUN"], data["TRIM_GUEST"], data["PRIVATE_API"]),
                             ("68719476736", "0", "1", "1"))
            self.assertIsNone(data["INJECTED"])
            self.assertFalse(os.path.exists(pwned))

    @unittest.skipUnless(shutil.which("qemu-img"), "qemu-img required")
    def test_phase_snapshot_resume_preserves_base_and_overlay(self):
        with open(INSTALL_SH, encoding="utf-8") as f:
            src = f.read()
        m_backing = re.search(r"(?ms)^qcow2_backing\(\) \{.*?^\}\n", src)
        m_snap = re.search(r"(?ms)^phase_snapshot\(\) \{.*?^\}\n", src)
        self.assertIsNotNone(m_backing, "qcow2_backing function not found")
        self.assertIsNotNone(m_snap, "phase_snapshot function not found")

        with tempfile.TemporaryDirectory() as d:
            fake_box = os.path.join(d, "fake-box")
            write_file(os.path.join(fake_box, "vm.sh"), "#!/usr/bin/env bash\nexit 0\n", executable=True)
            ample_df = os.path.join(d, "ample-df")
            write_file(
                os.path.join(ample_df, "df"),
                "#!/usr/bin/env bash\n"
                "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
                "echo '/dev/fake 104857600 1048576 103809024 1% /'\n",
                executable=True,
            )
            low_df = os.path.join(d, "low-df")
            write_file(
                os.path.join(low_df, "df"),
                "#!/usr/bin/env bash\n"
                "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
                "echo '/dev/fake 10485760 9437184 1048576 90% /'\n",
                executable=True,
            )
            harness = os.path.join(d, "snap.sh")
            write_file(
                harness,
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                f". {shlex.quote(os.path.join(REPO, 'lib', 'common.sh'))}\n"
                f"BOX_DIR={shlex.quote(fake_box)}\n"
                + m_backing.group(0)
                + "\n"
                + m_snap.group(0)
                + "\nphase_snapshot\n",
                executable=True,
            )

            raw_path = os.path.join(d, "payload.raw")
            payload = bytearray(2 * 1024 * 1024)
            payload[0:65536] = b"\x5a" * 65536
            payload[1024 * 1024:1024 * 1024 + 65536] = b"\xa5" * 65536
            with open(raw_path, "wb") as f:
                f.write(payload)
            template = os.path.join(d, "template.qcow2")
            subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", raw_path, template], check=True)

            def init_state(name):
                st = os.path.join(d, name)
                os.makedirs(os.path.join(st, "vm"))
                os.makedirs(os.path.join(st, "progress"))
                shutil.copyfile(template, os.path.join(st, "vm", "disk.qcow2"))
                write_file(os.path.join(st, "vm", "OVMF_VARS.fd"), f"vars-{name}\n")
                return st

            def run_snap(st, compress, low=False):
                df_dir = low_df if low else ample_df
                env = {
                    **os.environ,
                    "PATH": f"{df_dir}:{os.environ['PATH']}",
                    "BOX_CONF": os.devnull,
                    "STATE_DIR": st,
                    "SNAPSHOT": "1",
                    "COMPRESS_BASE": str(compress),
                    "DRY_RUN": "0",
                }
                return subprocess.run(["bash", harness], env=env, capture_output=True, text=True)

            def verify(st, expected_inode=None, expected_bytes=None):
                vmd = os.path.join(st, "vm")
                base = os.path.join(vmd, "base.qcow2")
                disk = os.path.join(vmd, "disk.qcow2")
                self.assertTrue(os.path.isfile(base))
                self.assertTrue(os.path.isfile(disk))
                st_base = os.stat(base)
                self.assertEqual(stat.S_IMODE(st_base.st_mode), 0o444)
                with open(base, "rb") as f:
                    base_bytes = f.read()
                if expected_inode is not None:
                    self.assertEqual(st_base.st_ino, expected_inode)
                if expected_bytes is not None:
                    self.assertEqual(base_bytes, expected_bytes)
                base_info = json.loads(subprocess.check_output(
                    ["qemu-img", "info", "--output=json", base], text=True
                ))
                self.assertEqual(base_info.get("format"), "qcow2")
                self.assertFalse(base_info.get("backing-filename"))
                subprocess.run(["qemu-img", "check", "-q", base], check=True)
                disk_info = json.loads(subprocess.check_output(
                    ["qemu-img", "info", "--output=json", disk], text=True
                ))
                self.assertEqual(disk_info.get("backing-filename"), "base.qcow2")
                subprocess.run(["qemu-img", "check", "-q", disk], check=True)
                out_raw = os.path.join(d, "verify.raw")
                subprocess.run(["qemu-img", "convert", "-f", "qcow2", "-O", "raw", disk, out_raw], check=True)
                with open(out_raw, "rb") as f:
                    self.assertEqual(f.read(), bytes(payload))
                os.unlink(out_raw)
                with open(os.path.join(vmd, "OVMF_VARS.fd"), "rb") as f1, \
                     open(os.path.join(vmd, "OVMF_VARS.base.fd"), "rb") as f2:
                    self.assertEqual(f1.read(), f2.read())
                self.assertTrue(os.path.isfile(os.path.join(st, "progress", "snapshot")))
                return st_base.st_ino, base_bytes

            # 1-3: Interrupted after overlay creation, before OVMF_VARS.base.fd / snapshot marker.
            for idx, (compress, low) in enumerate(((0, False), (1, True), (1, False))):
                st = init_state(f"overlay-{idx}")
                r0 = run_snap(st, compress, low=False)
                self.assertEqual(r0.returncode, 0, r0.stdout + r0.stderr)
                inode, base_bytes = verify(st)
                os.unlink(os.path.join(st, "progress", "snapshot"))
                os.unlink(os.path.join(st, "vm", "OVMF_VARS.base.fd"))
                r1 = run_snap(st, compress, low=low)
                self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
                verify(st, expected_inode=inode, expected_bytes=base_bytes)

            # 4: Interrupted after base.qcow2 exists and before disk.qcow2 overlay exists.
            st4 = init_state("missing-overlay")
            self.assertEqual(run_snap(st4, 0).returncode, 0)
            inode4, bytes4 = verify(st4)
            os.unlink(os.path.join(st4, "vm", "disk.qcow2"))
            os.unlink(os.path.join(st4, "progress", "snapshot"))
            os.unlink(os.path.join(st4, "vm", "OVMF_VARS.base.fd"))
            r4 = run_snap(st4, 0)
            self.assertEqual(r4.returncode, 0, r4.stdout + r4.stderr)
            verify(st4, expected_inode=inode4, expected_bytes=bytes4)

            # 5: Interrupted after base.qcow2 exists while disk.qcow2 is still standalone full disk.
            st5 = init_state("standalone-disk")
            self.assertEqual(run_snap(st5, 1).returncode, 0)
            inode5, bytes5 = verify(st5)
            shutil.copyfile(template, os.path.join(st5, "vm", "disk.qcow2"))
            os.unlink(os.path.join(st5, "progress", "snapshot"))
            os.unlink(os.path.join(st5, "vm", "OVMF_VARS.base.fd"))
            r5 = run_snap(st5, 1, low=True)
            self.assertEqual(r5.returncode, 0, r5.stdout + r5.stderr)
            verify(st5, expected_inode=inode5, expected_bytes=bytes5)

            # 6: Missing base.qcow2 while disk.qcow2 is already an overlay must fail, not self-reference.
            st6 = init_state("orphan-overlay")
            self.assertEqual(run_snap(st6, 0).returncode, 0)
            os.unlink(os.path.join(st6, "vm", "base.qcow2"))
            os.unlink(os.path.join(st6, "progress", "snapshot"))
            r6 = run_snap(st6, 0)
            self.assertNotEqual(r6.returncode, 0)
            self.assertFalse(os.path.exists(os.path.join(st6, "vm", "base.qcow2")))

    def test_help_and_early_smoke_test_refusal(self):
        for flag in ("--help", "-h"):
            r = self.run_cmd([INSTALL_SH, flag], dict(os.environ))
            self.assertEqual(r.returncode, 0, r.stderr)
            lines = r.stdout.splitlines()
            self.assertTrue(lines)
            self.assertTrue(all(line.startswith("#") for line in lines), lines[-3:])
            self.assertNotIn("erases and installs nothing", r.stdout.lower())

        for rel, expected in (
            ("vm/disk.qcow2", "refuses to erase"),
            ("vm/base.qcow2", "refuses to erase"),
            ("progress/macos-installed", "already installed"),
        ):
            with tempfile.TemporaryDirectory() as d:
                env, conf, state, _, _ = make_env(
                    d,
                    extra_bins={"sudo": "#!/usr/bin/env bash\necho SUDO_CALLED >&2\nexit 99\n"},
                )
                target = os.path.join(state, rel)
                write_file(target, "KEEP\n")
                for args in (
                    ["--smoke-test", "--lean", "--no-service"],
                    ["--smoke-test", "--dry-run", "--no-service"],
                ):
                    r = self.run_cmd([INSTALL_SH] + args, env)
                    self.assertNotEqual(r.returncode, 0, f"{rel} {args} unexpectedly succeeded")
                    self.assertIn(expected, r.stderr)
                    self.assertNotIn("SUDO_CALLED", r.stderr)
                    self.assertFalse(os.path.exists(conf))
                    self.assertFalse(os.path.exists(os.path.join(state, "install.lock")))
                    with open(target, encoding="utf-8") as f:
                        self.assertEqual(f.read(), "KEEP\n")

    def test_bind_lan_without_ip_and_runtime_rejects_cache_unsafe(self):
        common_sh = os.path.join(REPO, "lib", "common.sh")
        with tempfile.TemporaryDirectory() as d:
            # 1. vm_runtime_matches must reject install-only cache=unsafe on -drive.
            state = os.path.join(d, "state")
            vmd = os.path.join(state, "vm")
            os.makedirs(vmd)
            base_args = [
                sys.executable, "-c", "import time; time.sleep(30)",
                "-name", "imtest-rt", "-m", "4096",
                "-smp", "2,cores=2,sockets=1,threads=1",
                "-netdev", "user,id=net0,hostfwd=tcp:127.0.0.1:19234-:1234,hostfwd=tcp:127.0.0.1:19222-:22",
                "-drive",
            ]
            for drive_opt, expect_rc in (
                ("id=MacHDD,if=none,file=/tmp/disk.qcow2,format=qcow2,discard=unmap,cache=unsafe", 1),
                ("id=MacHDD,if=none,file=/tmp/disk.qcow2,format=qcow2,discard=unmap", 0),
            ):
                proc = subprocess.Popen(base_args + [drive_opt])
                try:
                    write_file(os.path.join(vmd, "qemu.pid"), f"{proc.pid}\n")
                    r = subprocess.run(
                        [shutil.which("bash") or "/bin/bash", "-c", f'. {shlex.quote(common_sh)}; vm_runtime_matches'],
                        env={
                            **os.environ,
                            "BOX_CONF": os.devnull,
                            "STATE_DIR": state,
                            "VM_NAME": "imtest-rt",
                            "BIND_ADDR": "127.0.0.1",
                            "BB_PORT": "19234",
                            "SSH_PORT": "19222",
                            "RAM_MB": "4096",
                            "CPUS": "2",
                        },
                        capture_output=True, text=True,
                    )
                    self.assertEqual(r.returncode, expect_rc, f"{drive_opt}: {r.stdout}{r.stderr}")
                finally:
                    proc.terminate()
                    proc.wait(timeout=5)

            # 2. resolve_bind_addr lan must still detect a host IPv4 when ip is absent.
            no_ip_bin = os.path.join(d, "no-ip-bin")
            os.makedirs(no_ip_bin)
            os.symlink(sys.executable, os.path.join(no_ip_bin, "python3"))
            for tool in ("dirname", "nproc", "date"):
                src = shutil.which(tool)
                if src:
                    os.symlink(src, os.path.join(no_ip_bin, tool))
            bash_bin = shutil.which("bash") or "/bin/bash"
            ip_bin = shutil.which("ip")
            r_lan = subprocess.run(
                [bash_bin, "-c", f'. {shlex.quote(common_sh)}; resolve_bind_addr lan'],
                env={"PATH": no_ip_bin, "BOX_CONF": os.devnull},
                capture_output=True, text=True,
            )
            if ip_bin:
                r_with_ip = subprocess.run(
                    [bash_bin, "-c", f'. {shlex.quote(common_sh)}; resolve_bind_addr lan'],
                    env={**os.environ, "BOX_CONF": os.devnull},
                    capture_output=True, text=True,
                )
                if r_with_ip.returncode == 0:
                    self.assertEqual(r_lan.returncode, 0, r_lan.stderr)
                    detected = r_lan.stdout.strip()
                    self.assertNotIn(detected, ("", "127.0.0.1", "0.0.0.0"))
                    chk = subprocess.run(
                        [ip_bin, "-4", "-o", "addr", "show", "to", detected],
                        capture_output=True, text=True,
                    )
                    self.assertIn("inet ", chk.stdout)


if __name__ == "__main__":
    unittest.main()
