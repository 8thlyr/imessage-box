#!/usr/bin/env python3
"""Behavioral regression tests for install.sh preflight, dry-run, config persistence, and download resume."""
import hashlib
import http.server
import io
import json
import os
import re
import shlex
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_SH = os.path.join(REPO, "install.sh")
REAL_CURL = shutil.which("curl")


def sha256_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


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


class _DownloadHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self.server.hits.append((self.path, self.headers.get("Range")))
        payload = self.server.files.get(self.path)
        if payload is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        mode = self.server.modes.get(self.path, "range")
        if mode == "ignore-range":
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if mode == "drop-once" and self.path not in self.server.dropped:
            self.server.dropped.add(self.path)
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload[: len(payload) // 3])
            self.wfile.flush()
            return
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start = int(rng.split("=", 1)[1].split("-", 1)[0])
            if start >= len(payload):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(payload)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            chunk = payload[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _ThreadedHTTP(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True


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
            r = self.run_cmd([INSTALL_SH, "--check"], env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("CPU: unknown", r.stderr)
            self.assertIn("config: defaults", r.stderr)
            self.assertFalse(os.path.exists(state))

        with tempfile.TemporaryDirectory() as d:
            # Missing flags line must produce a clear virtualization error, not silent exit
            env, *_ = make_env(d, cpuinfo="vendor_id\t: GenuineIntel\nmodel name\t: Bare CPU\n")
            r = self.run_cmd([INSTALL_SH, "--check"], env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("VT-x or AMD-V", r.stderr)

        with tempfile.TemporaryDirectory() as d:
            # Broken qemu-system-x86_64 must warn clearly instead of aborting silently
            env, *_ = make_env(d, qemu_ok=False)
            r = self.run_cmd([INSTALL_SH, "--check"], env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("qemu-system-x86_64 failed to run", r.stderr)

    def test_preflight_validates_config_busy_port_bind_and_sip_warning(self):
        # Busy port + invalid enum/range config options caught in one --check pass (using real ss)
        with tempfile.TemporaryDirectory() as d, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            busy_port = s.getsockname()[1]
            conf_text = (
                "BIND_ADDR=127.0.0.1\n"
                f"BB_PORT={busy_port}\n"
                "VNC_PORT=6500\n"
                "DISK_BUS=ide\n"
                "VNC_MODE=bogus\n"
                "SIP=maybe\n"
                "RAM_MB=1024\n"
            )
            env, _, state, _, _ = make_env(d, stub_ss=False, conf_text=conf_text)
            r = self.run_cmd([INSTALL_SH, "--check"], env)
            combined = r.stdout + r.stderr
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(os.path.exists(state))
            for expected in (
                f"127.0.0.1:{busy_port} is already in use",
                "VNC_PORT must be 5900-5999",
                "DISK_BUS must be sata or nvme",
                "VNC_MODE must be ondemand or always",
                "SIP must be off or on",
                "RAM_MB must be >= 2048",
            ):
                self.assertIn(expected, combined)

        # Numeric validation edge cases and empty --bind flag
        for bad_conf, expect in [
            ("DISK_GB=64G\n", "DISK_GB must be a positive integer"),
            ("DISK_GB=abc\n", "DISK_GB must be a positive integer"),
            ("VNC_PORT=abc\n", "VNC_PORT must be 5900-5999"),
            ("BB_PORT=abc\n", "BB_PORT must be 1-65535"),
            ("SSH_PORT=70000\n", "SSH_PORT must be 1-65535"),
            ("PROV_PORT=0\n", "PROV_PORT must be 1-65535"),
            ("BIND_ADDR=203.0.113.99\n", "BIND_ADDR 203.0.113.99 is not on any local interface"),
        ]:
            with tempfile.TemporaryDirectory() as d:
                env, *_ = make_env(d, conf_text=bad_conf)
                r = self.run_cmd([INSTALL_SH, "--check"], env)
                self.assertNotEqual(r.returncode, 0, f"{bad_conf} unexpectedly passed")
                self.assertIn(expect, r.stderr)

        with tempfile.TemporaryDirectory() as d:
            env, *_ = make_env(d, conf_text="SIP=on\nPRIVATE_API=1\n")
            r_sip = self.run_cmd([INSTALL_SH, "--check"], env)
            self.assertEqual(r_sip.returncode, 0, r_sip.stderr)
            self.assertIn("PRIVATE_API=1 requires SIP=off", r_sip.stdout + r_sip.stderr)
            for flag in (["--check", "--bind", ""], ["--check", "--bind="]):
                r = self.run_cmd([INSTALL_SH] + flag, env)
                self.assertNotEqual(r.returncode, 0, f"{flag} unexpectedly passed")
                self.assertIn("--bind requires a value", r.stderr)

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

    @unittest.skipUnless(REAL_CURL, "curl not installed")
    def test_download_partial_resume_416_ignore_range_and_idempotency(self):
        # Build a tiny valid OpenCore zip fixture containing macserial.linux and a BlueBubbles fixture
        oc_buf = io.BytesIO()
        with zipfile.ZipFile(oc_buf, "w") as zf:
            zf.writestr("Utilities/macserial/macserial.linux", b"#!/bin/sh\necho fake-macserial\n")
        oc_bytes = oc_buf.getvalue()
        bb_bytes = b"bluebubbles-fixture-payload-" * 3000
        oc_sha = hashlib.sha256(oc_bytes).hexdigest()
        bb_sha = hashlib.sha256(bb_bytes).hexdigest()

        oc_path = "/acidanthera/OpenCorePkg/releases/download/1.0.8/OpenCore-1.0.8-RELEASE.zip"
        bb_path = "/BlueBubblesApp/bluebubbles-server/releases/download/v1.9.12/BlueBubbles-1.9.12-mac.zip"

        srv = _ThreadedHTTP(("127.0.0.1", 0), _DownloadHandler)
        srv.files = {oc_path: oc_bytes, bb_path: bb_bytes}
        srv.modes = {oc_path: "range", bb_path: "range"}
        srv.hits = []
        srv.dropped = set()
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as d:
                inst = make_sysroot_install(d)
                # Redirect GitHub URLs in curl wrapper to our local HTTP server; keep all real curl flags
                curl_wrapper = (
                    "#!/usr/bin/env bash\n"
                    "args=()\n"
                    "for a in \"$@\"; do\n"
                    f"  args+=(\"${{a//https:\\/\\/github.com/http://127.0.0.1:{port}}}\")\n"
                    "done\n"
                    f"exec {REAL_CURL} \"${{args[@]}}\"\n"
                )
                conf_text = (
                    f"OPENCORE_SHA256={oc_sha}\n"
                    f"BB_SHA256={bb_sha}\n"
                )
                # Stop cleanly right after downloads() in secrets_gen via ssh-keygen stub
                env, _, _, cache, _ = make_env(
                    d,
                    conf_text=conf_text,
                    extra_bins={
                        "curl": curl_wrapper,
                        "sudo": "#!/usr/bin/env bash\nexit 0\n",
                        "ssh-keygen": "#!/usr/bin/env bash\necho STOP_AFTER_DOWNLOADS >&2; exit 88\n",
                    },
                )
                # Pre-populate OSX-KVM + BaseSystem.img so downloads() only runs the two fetch() calls
                write_file(os.path.join(cache, "OSX-KVM-4c378a4b5e0b/OpenCore/OpenCore.qcow2"), "oc")
                write_file(os.path.join(cache, "macos-ventura/BaseSystem.img"), "img")

                oc_out = os.path.join(cache, "OpenCore-1.0.8-RELEASE.zip")
                bb_out = os.path.join(cache, "BlueBubbles-1.9.12-mac.zip")

                # Case 1: Partial .part resume (HTTP 206) for OpenCore + oversized .part (HTTP 416 fallback) for BlueBubbles
                with open(oc_out + ".part", "wb") as f:
                    f.write(oc_bytes[: len(oc_bytes) // 2])
                with open(bb_out + ".part", "wb") as f:
                    f.write(bb_bytes + b"OVERSIZED")
                r = self.run_cmd([inst], env)
                self.assertIn("downloads ready", r.stdout + r.stderr)
                self.assertEqual(sha256_file(oc_out), oc_sha)
                self.assertEqual(sha256_file(bb_out), bb_sha)
                self.assertTrue(os.access(os.path.join(cache, "macserial"), os.X_OK))
                oc_ranges = [rng for p, rng in srv.hits if p == oc_path]
                bb_ranges = [rng for p, rng in srv.hits if p == bb_path]
                self.assertEqual(oc_ranges, [f"bytes={len(oc_bytes) // 2}-"])
                self.assertEqual(bb_ranges, [f"bytes={len(bb_bytes) + 9}-", None])

                # Case 2: Idempotent re-run AND already-complete .part make 0 HTTP requests
                srv.hits.clear()
                os.replace(bb_out, bb_out + ".part")
                r2 = self.run_cmd([inst], env)
                self.assertIn("downloads ready", r2.stdout + r2.stderr)
                self.assertTrue(os.path.isfile(bb_out))
                self.assertEqual(srv.hits, [])

                # Case 3: Mirror ignores Range (returns 200) + mid-stream drop then resume
                os.unlink(oc_out)
                os.unlink(bb_out)
                srv.modes = {oc_path: "ignore-range", bb_path: "drop-once"}
                with open(oc_out + ".part", "wb") as f:
                    f.write(oc_bytes[:50])
                srv.hits.clear()
                r3 = self.run_cmd([inst], env)
                self.assertNotEqual(r3.returncode, 0)
                self.assertTrue(os.path.isfile(oc_out))
                self.assertTrue(os.path.isfile(bb_out + ".part"))
                r4 = self.run_cmd([inst], env)
                self.assertIn("downloads ready", r4.stdout + r4.stderr)
                self.assertEqual(sha256_file(bb_out), bb_sha)
        finally:
            srv.shutdown()
            srv.server_close()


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


if __name__ == "__main__":
    unittest.main()
