#!/usr/bin/env python3
"""Behavioral regression tests guarding against failures seen in real imessage-box installs."""
import fcntl
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_repo_file(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


class TestTraceRegressions(unittest.TestCase):
    def test_provision_files_and_events(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "serve")
            os.mkdir(root)
            events = os.path.join(d, "events")
            archive = os.path.join(d, "archive")
            payload = bytes(range(256)) * 257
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

    def test_common_network_helpers_under_pipefail(self):
        script = r"""
set -euo pipefail
. ./lib/common.sh
ip() {
    echo '1: tun0 inet 10.1.1.2 peer 10.1.1.1/32'
    awk 'BEGIN {for (i=2;i<10000;i++) print i ": eth0 inet 10.1.1.10/24"}'
}
bind_addr_assigned 10.1.1.2
if bind_addr_assigned 10.1.1.1; then exit 1; fi
ss() {
    echo 'LISTEN 0 128 100.64.0.1%tailscale0:1234 0.0.0.0:*'
    awk 'BEGIN {for (i=1;i<=5000;i++) print "LISTEN 0 128 192.0.2.42:1234 0.0.0.0:*"}'
}
if port_free 100.64.0.1 1234 || port_free 0.0.0.0 1234; then exit 1; fi
port_free 100.64.0.2 1234
port_free 100.64.0.1 1234 100.64.0.1
if port_free 192.0.2.42 1234 100.64.0.1; then exit 1; fi
"""
        subprocess.run(["bash", "-c", script], cwd=REPO, check=True,
                       env={**os.environ, "BOX_CONF": os.devnull})

    def test_vm_apply_config_dry_run_renders_unit(self):
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "box 100%.conf")
            with open(conf, "w") as f:
                f.write(
                    "BIND_ADDR=100.64.0.10\n"
                    "RAM_MB=3072\nMEM_HIGH_MB=3584\nMEM_MAX_MB=4096\n"
                    "MEM_SWAP_MAX_MB=0\nCPU_QUOTA=150%\nIO_WEIGHT=50\n"
                )
            res = subprocess.run(
                [os.path.join(REPO, "vm.sh"), "apply-config", "--dry-run"],
                env={**os.environ, "BOX_CONF": conf},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("BIND_ADDR=100.64.0.10", res.stdout)
            self.assertIn("RAM_MB=3072", res.stdout)
            self.assertIn("MemoryHigh=3584M", res.stdout)
            self.assertIn("MemoryMax=4096M", res.stdout)
            self.assertIn("MemorySwapMax=0M", res.stdout)
            self.assertIn("CPUQuota=150%", res.stdout)
            self.assertIn(f'Environment="BOX_CONF={conf.replace("%", "%%")}"', res.stdout)

            # Empty optional cgroup caps omit those directives.
            empty_conf = os.path.join(d, "empty-limits.conf")
            with open(empty_conf, "w") as f:
                f.write(
                    "MEM_HIGH_MB=\nMEM_MAX_MB=\nMEM_SWAP_MAX_MB=\n"
                    "CPU_QUOTA=\nIO_WEIGHT=\nOOM_SCORE_ADJUST=\n"
                )
            res_empty = subprocess.run(
                [os.path.join(REPO, "vm.sh"), "apply-config", "--dry-run"],
                env={**os.environ, "BOX_CONF": empty_conf},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_empty.returncode, 0, res_empty.stderr)
            for omitted in ("MemoryHigh=", "MemoryMax=", "MemorySwapMax=", "CPUQuota=", "IOWeight=", "OOMScoreAdjust="):
                self.assertNotIn(omitted, res_empty.stdout)

            # Invalid VM/unit/cgroup settings must be rejected before rendering or installing.
            for bad_kv in (
                "VM_NAME='bad name'",
                "VM_NAME='bad@name'",
                "VM_NAME='-bad'",
                "CPUS=0\nCPU_QUOTA=",
                "RAM_MB=0",
                "RAM_MB=1024",
                "BB_PORT=0",
                "SSH_PORT=70000",
                "VNC_PORT=8080",
                "VNC_MODE=bogus",
                "DISK_BUS=nvm",
                "NICE=999",
                "OOM_SCORE_ADJUST=9999",
                "MEM_HIGH_MB=notanumber",
                "MEM_MAX_MB=notanumber",
                "MEM_SWAP_MAX_MB=notanumber",
                "CPU_QUOTA=notaquota",
                "IO_WEIGHT=99999",
            ):
                bad_conf = os.path.join(d, "bad.conf")
                with open(bad_conf, "w") as f:
                    f.write(bad_kv + "\n")
                res_bad = subprocess.run(
                    [os.path.join(REPO, "vm.sh"), "apply-config", "--dry-run"],
                    env={**os.environ, "BOX_CONF": bad_conf},
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(res_bad.returncode, 0, f"{bad_kv} unexpectedly passed")
                self.assertIn(bad_kv.split("=", 1)[0], res_bad.stderr)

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
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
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
                header_block = src.split('if [ -f "$L/.done" ]; then', 1)[0]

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

    def test_firstboot_config_failure_does_not_touch_bbconfig(self):
        src = read_repo_file("guest", "firstboot.sh")
        header = src.split('if [ -f "$L/.done" ]; then', 1)[0]
        start = src.index("# --- BlueBubbles config:")
        end = src.index("# --- start BlueBubbles at every login")
        block = src[start:end]
        for fail_mode, expected_msg in (("update", "config update failed"), ("insert", "config insert failed")):
            with tempfile.TemporaryDirectory() as d:
                box_dir = os.path.join(d, "imessage-box")
                os.makedirs(box_dir)
                with open(os.path.join(box_dir, "box.env"), "w") as f:
                    f.write("REPORT_URL=''\nPRIVATE_API=0\n")
                home_d = os.path.join(d, "home")
                db_dir = os.path.join(home_d, "Library/Application Support/bluebubbles-server")
                os.makedirs(db_dir)
                with open(os.path.join(db_dir, "config.db"), "w"):
                    pass
                bin_dir = os.path.join(d, "bin")
                os.makedirs(bin_dir)
                stub = os.path.join(bin_dir, "sqlite3")
                with open(stub, "w") as f:
                    f.write(
                        "#!/usr/bin/env python3\n"
                        "import os, sys\n"
                        "sql = sys.argv[-1]\n"
                        "mode = os.environ.get('FAIL_MODE', '')\n"
                        "if \"select count(*) from config where name='proxy_service'\" in sql:\n"
                        "    print(1); sys.exit(0)\n"
                        "if sql.startswith('update '):\n"
                        "    sys.exit(1 if mode == 'update' and \"name='password'\" in sql else 0)\n"
                        "if sql.startswith('select count(*) from config'):\n"
                        "    print(0 if mode == 'insert' else 1); sys.exit(0)\n"
                        "if sql.startswith('insert '):\n"
                        "    sys.exit(1 if mode == 'insert' and \"'password'\" in sql else 0)\n"
                        "sys.exit(0)\n"
                    )
                os.chmod(stub, 0o755)
                harness = os.path.join(d, "firstboot-config.sh")
                with open(harness, "w") as f:
                    f.write(header)
                    f.write("au() { :; }\nsleep() { :; }\npkill() { :; }\nosascript() { :; }\nchown() { :; }\n")
                    f.write(f"GUEST_USER=guest\nHOME_D='{home_d}'\nAPP=/Applications/BlueBubbles.app\n")
                    f.write("BB_PASSWORD='pw'\"'\"'test'\nSERVER_URL='http://example.test'\n")
                    f.write(block)
                env = {**os.environ, "PATH": bin_dir + os.pathsep + os.environ["PATH"],
                       "IMESSAGE_BOX_DIR": box_dir, "FIRSTBOOT_PLIST": os.path.join(d, "fb.plist"),
                       "FAIL_MODE": fail_mode}
                res = subprocess.run(["bash", harness], env=env, capture_output=True, text=True)
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn(expected_msg, res.stdout)
                self.assertIn("firstboot-error", res.stdout)
                self.assertFalse(os.path.exists(os.path.join(box_dir, ".bbconfig")),
                                 ".bbconfig must not be touched after a failed config write")

    def test_vm_compact_restores_service_on_failure_and_cleans_temp_image(self):
        """If qemu-img convert or check fails during compact, the stopped service must be restarted."""
        with tempfile.TemporaryDirectory() as d:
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
                "df",
                'echo "Filesystem 1024-blocks Used Available Capacity Mounted on"\n'
                'echo "/dev/vda1 10485760 1048576 9437184 10% /"\n',
            )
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

            # uninstall.sh also refuses root before deleting existing state.
            uninst_state = os.path.join(d, "uninst-state")
            os.makedirs(uninst_state)
            res_un = subprocess.run(
                ["unshare", "-r", os.path.join(REPO, "uninstall.sh"), "--yes"],
                env={**env, "STATE_DIR": uninst_state},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_un.returncode, 0)
            self.assertIn("do not run ./uninstall.sh as root", res_un.stderr)
            self.assertTrue(os.path.isdir(uninst_state))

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

    def test_vm_help_and_subcommand_arg_validation(self):
        """vm.sh -h/--help exits 0 and subcommands reject unexpected flags/args without mutating state."""
        with tempfile.TemporaryDirectory() as d:
            state_dir = os.path.join(d, "state")
            vmd = os.path.join(state_dir, "vm")
            shots = os.path.join(state_dir, "shots")
            mock_bin = os.path.join(d, "bin")
            mut_log = os.path.join(d, "mutations.log")
            os.makedirs(vmd)
            os.makedirs(shots)
            os.makedirs(mock_bin)

            for name in ("qemu-img", "systemctl", "sudo", "ssh"):
                path = os.path.join(mock_bin, name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(f'#!/usr/bin/env bash\necho "{name} $*" >> "{mut_log}"\nexit 0\n')
                os.chmod(path, 0o755)

            with open(os.path.join(vmd, "disk.qcow2"), "w", encoding="utf-8") as f:
                f.write("original-disk")
            with open(os.path.join(vmd, "base.qcow2"), "w", encoding="utf-8") as f:
                f.write("base-disk")
            with open(os.path.join(vmd, "OVMF_VARS.fd"), "w", encoding="utf-8") as f:
                f.write("original-nvram")
            with open(os.path.join(vmd, "OVMF_VARS.base.fd"), "w", encoding="utf-8") as f:
                f.write("base-nvram")

            env = {
                **os.environ,
                "PATH": f"{mock_bin}:{os.environ['PATH']}",
                "BOX_CONF": os.path.join(d, "no-box.conf"),
                "STATE_DIR": state_dir,
                "VM_NAME": "imessage-box-arg-test",
            }
            vm_sh = os.path.join(REPO, "vm.sh")

            for flag in ("-h", "--help"):
                res = subprocess.run(
                    [vm_sh, flag], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("start", res.stdout)
                self.assertIn("reset", res.stdout)

            for args in (
                ["reset", "--help"],
                ["compact", "--help"],
                ["apply-config", "--help"],
                ["stop", "--help"],
                ["start", "--help"],
                ["restart", "--help"],
                ["shot", "--help"],
                ["vnc", "--help"],
                ["private-api", "--help"],
            ):
                res = subprocess.run(
                    [vm_sh, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True
                )
                self.assertEqual(res.returncode, 0, f"{args}: {res.stderr}")
                self.assertIn("vm.sh", res.stdout)

            for args in (
                ["--help", "extra"],
                ["reset", "--bogus"],
                ["reset", "extra"],
                ["compact", "--bogus"],
                ["compact", "extra"],
                ["apply-config", "--bogus"],
                ["apply-config", "--dry-run", "--bogus"],
                ["stop", "--bogus"],
                ["stop", "notanumber"],
                ["stop", "1", "extra"],
                ["start", "--bogus"],
                ["start", "extra"],
                ["restart", "--bogus"],
                ["restart", "extra"],
                ["shot", "--bogus"],
                ["shot", "testshot", "--bogus"],
                ["vnc", "status", "--bogus"],
                ["vnc", "off", "--bogus"],
                ["private-api", "status", "--bogus"],
                ["private-api", "off", "--bogus"],
            ):
                res = subprocess.run(
                    [vm_sh, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True
                )
                self.assertNotEqual(res.returncode, 0, f"expected failure for {args}")

            self.assertFalse(os.path.exists(mut_log), "no side-effect commands should have run")
            with open(os.path.join(vmd, "disk.qcow2"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "original-disk")
            with open(os.path.join(vmd, "OVMF_VARS.fd"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "original-nvram")

    def test_vm_restart_systemd_surfaces_start_error(self):
        """A systemd restart must print the vm.sh start error instead of only the generic systemctl failure."""
        with tempfile.TemporaryDirectory() as d:
            state_dir = os.path.join(d, "state")
            vmd = os.path.join(state_dir, "vm")
            mock_bin = os.path.join(d, "bin")
            journal = os.path.join(d, "journal.log")
            os.makedirs(vmd)
            os.makedirs(mock_bin)
            for name in ("disk.qcow2", "opencore-run.qcow2"):
                open(os.path.join(vmd, name), "w").close()

            def write_exe(name, content):
                path = os.path.join(mock_bin, name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write("#!/usr/bin/env bash\n" + content)
                os.chmod(path, 0o755)

            write_exe("sudo", 'exec "$@"\n')
            write_exe(
                "systemctl",
                'if [[ "$1" == "--no-ask-password" ]]; then shift; fi\n'
                'if [[ "$1" == "is-enabled" ]]; then exit 0; fi\n'
                'if [[ "$1" == "restart" ]]; then\n'
                '  if [[ "${MOCK_RUN_START:-1}" == 1 ]]; then "$MOCK_VM_SH" start >/dev/null 2>>"$MOCK_JOURNAL"; fi\n'
                '  echo "Job for imessage-box.service failed because the control process exited with error code." >&2\n'
                '  echo \'See "systemctl status imessage-box.service" and "journalctl -xeu imessage-box.service" for details.\' >&2\n'
                '  exit 1\n'
                'fi\n'
                'exit 0\n',
            )
            write_exe(
                "journalctl",
                'if [[ -s "$MOCK_JOURNAL" ]]; then cat "$MOCK_JOURNAL"; exit 0; fi\n'
                'exit 1\n',
            )
            env = {
                **os.environ,
                "PATH": f"{mock_bin}:{os.environ['PATH']}",
                "BOX_CONF": os.path.join(d, "no-box.conf"),
                "STATE_DIR": state_dir,
                "VM_NAME": "imessage-box-restart-test",
                "MOCK_VM_SH": os.path.join(REPO, "vm.sh"),
                "MOCK_JOURNAL": journal,
            }

            # ExecStart fails on the disk lock held by another operation; systemd keeps
            # that stderr out of systemctl's own output, but vm.sh restart must surface it.
            dir_fd = os.open(state_dir, os.O_RDONLY)
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX)
                res = subprocess.run(
                    [os.path.join(REPO, "vm.sh"), "restart"],
                    env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                )
            finally:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
                os.close(dir_fd)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("another VM startup, backup or disk operation is in progress", res.stderr)

            # If start never ran (e.g. unit failure), fall back to the unit journal.
            with open(journal, "w", encoding="utf-8") as f:
                f.write("11:43:38 ERROR: BIND_ADDR 127.0.0.2 is not on any local interface\n")
            res_journal = subprocess.run(
                [os.path.join(REPO, "vm.sh"), "restart"],
                env={**env, "MOCK_RUN_START": "0"},
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
            )
            self.assertNotEqual(res_journal.returncode, 0)
            self.assertIn("BIND_ADDR 127.0.0.2 is not on any local interface", res_journal.stderr)

            # A non-zero QEMU exit (without die) must fail vm.sh start and surface stderr.
            secrets_dir = os.path.join(state_dir, "secrets")
            os.makedirs(secrets_dir, exist_ok=True)
            with open(os.path.join(vmd, "osk"), "w", encoding="utf-8") as f:
                f.write("dummy-osk\n")
            with open(os.path.join(secrets_dir, "smbios-rom-mac"), "w", encoding="utf-8") as f:
                f.write("52:54:00:12:34:56\n")
            write_exe("ss", "exit 0\n")
            write_exe("qemu-system-x86_64", 'echo "qemu start error: boom" >&2\nexit 1\n')
            res_qemu = subprocess.run(
                [os.path.join(REPO, "vm.sh"), "start"],
                env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            )
            self.assertNotEqual(res_qemu.returncode, 0)
            self.assertIn("qemu start error: boom", res_qemu.stderr)
            self.assertFalse(os.path.exists(os.path.join(vmd, "manual-running")))

    def test_vm_private_api_verifies_restart_and_fails_with_hint(self):
        """private-api on|off must fail non-zero with a recovery hint when BlueBubbles or helper fails."""
        with tempfile.TemporaryDirectory() as d:
            state_dir = os.path.join(d, "state")
            vmd = os.path.join(state_dir, "vm")
            secrets = os.path.join(state_dir, "secrets")
            mock_bin = os.path.join(d, "bin")
            mode_file = os.path.join(d, "bb.mode")
            box_conf = os.path.join(d, "box.conf")
            os.makedirs(vmd)
            os.makedirs(secrets)
            os.makedirs(mock_bin)

            for fname, content in (
                ("bluebubbles-password", "pw"),
                ("mac-user-password", "macpw"),
                ("guest_ssh_ed25519", "key\n"),
            ):
                with open(os.path.join(secrets, fname), "w", encoding="utf-8") as f:
                    f.write(content)

            lock = threading.Lock()
            poll_state = {"tag": None, "hits": 0}

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    pass

                def send_json(self, code, payload):
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    path = urllib.parse.urlsplit(self.path).path
                    with open(mode_file, encoding="utf-8") as f:
                        mode = f.read().strip()
                    if mode.startswith("drop_mid_poll"):
                        with lock:
                            if poll_state["tag"] != mode:
                                poll_state["tag"] = mode
                                poll_state["hits"] = 0
                            poll_state["hits"] += 1
                            hit = poll_state["hits"]
                        mode = "helper_disconnected" if hit == 1 else "down"
                    if mode == "down":
                        self.send_json(503, {"status": 503, "message": "down"})
                        return
                    if path == "/api/v1/ping":
                        self.send_json(200, {"status": 200, "data": "pong"})
                        return
                    if path == "/api/v1/server/info":
                        if mode == "up_on":
                            data = {"private_api": True, "helper_connected": True}
                        elif mode == "up_off":
                            data = {"private_api": False, "helper_connected": False}
                        elif mode == "helper_disconnected":
                            data = {"private_api": True, "helper_connected": False}
                        else:
                            self.send_json(503, {"status": 503})
                            return
                        self.send_json(200, {"status": 200, "data": data})
                        return
                    self.send_json(404, {"status": 404})

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
            srv_thread.start()

            vm_name = f"imessage-box-papi-{os.getpid()}"
            dummy_vm = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)", "-name", vm_name, "-dummy"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                with open(os.path.join(vmd, "qemu.pid"), "w", encoding="utf-8") as f:
                    f.write(f"{dummy_vm.pid}\n")
                with open(box_conf, "w", encoding="utf-8") as f:
                    f.write(
                        f'VM_NAME="{vm_name}"\n'
                        f'STATE_DIR="{state_dir}"\n'
                        f'BIND_ADDR="127.0.0.1"\n'
                        f'BB_PORT="{srv.server_port}"\n'
                        f'SSH_PORT="22299"\n'
                    )

                sleep_stub = os.path.join(mock_bin, "sleep")
                with open(sleep_stub, "w", encoding="utf-8") as f:
                    f.write("#!/usr/bin/env bash\nexit 0\n")
                os.chmod(sleep_stub, 0o755)

                ssh_stub = os.path.join(mock_bin, "ssh")
                with open(ssh_stub, "w", encoding="utf-8") as f:
                    f.write(
                        "#!/usr/bin/env bash\n"
                        "set -euo pipefail\n"
                        "stdin_data=''\n"
                        "if [[ ! -t 0 ]]; then stdin_data=\"$(cat)\"; fi\n"
                        "payload=\"$*\n$stdin_data\"\n"
                        "if [[ \"$payload\" == *csrutil* ]]; then\n"
                        "  echo 'System Integrity Protection status: disabled.'\n"
                        "  exit 0\n"
                        "fi\n"
                        "if [[ \"$payload\" == *sqlite3* ]]; then\n"
                        "  [[ \"$stdin_data\" == *'set -euo pipefail'* ]] || { echo 'missing set -e in heredoc' >&2; exit 9; }\n"
                        "  if [[ \"${MOCK_SSH_FAIL:-0}\" == 1 ]]; then exit 1; fi\n"
                        "  printf '%s\\n' \"${POST_RESTART_MODE:?}\" > \"${BB_MODE_FILE:?}\"\n"
                        "fi\n"
                        "exit 0\n"
                    )
                os.chmod(ssh_stub, 0o755)

                base_env = {
                    k: v for k, v in os.environ.items()
                    if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
                }
                base_env.update({
                    "PATH": f"{mock_bin}:{os.environ['PATH']}",
                    "BOX_CONF": box_conf,
                    "STATE_DIR": state_dir,
                    "VM_NAME": vm_name,
                    "BB_MODE_FILE": mode_file,
                })
                vm_sh = os.path.join(REPO, "vm.sh")

                def run_papi(action, init_mode, post_mode, ssh_fail=False):
                    with open(mode_file, "w", encoding="utf-8") as f:
                        f.write(init_mode + "\n")
                    return subprocess.run(
                        [vm_sh, "private-api", action],
                        env={
                            **base_env,
                            "POST_RESTART_MODE": post_mode,
                            "MOCK_SSH_FAIL": "1" if ssh_fail else "0",
                        },
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                    )

                for action, init_m, post_m, ssh_fail in (
                    ("off", "up_on", "down", False),
                    ("on", "up_off", "helper_disconnected", False),
                    ("on", "up_off", "drop_mid_poll:1", False),
                    ("on", "up_off", "up_on", True),
                ):
                    res = run_papi(action, init_m, post_m, ssh_fail=ssh_fail)
                    self.assertNotEqual(res.returncode, 0, f"{action}/{post_m}: {res.stdout}{res.stderr}")
                    self.assertIn("doctor.sh", res.stdout + res.stderr)

                res_on = run_papi("on", "up_off", "up_on")
                self.assertEqual(res_on.returncode, 0, res_on.stdout + res_on.stderr)

                res_off = run_papi("off", "up_on", "up_off")
                self.assertEqual(res_off.returncode, 0, res_off.stdout + res_off.stderr)
            finally:
                dummy_vm.terminate()
                dummy_vm.wait(timeout=3)
                srv.shutdown()
                srv.server_close()

    def test_sync_guest_server_address_waits_for_bb_and_verifies_live_url(self):
        """sync_guest_server_address must wait for BlueBubbles boot before SSH and verify server/info."""
        with tempfile.TemporaryDirectory() as d:
            state_dir = os.path.join(d, "state")
            vmd = os.path.join(state_dir, "vm")
            secrets = os.path.join(state_dir, "secrets")
            mock_bin = os.path.join(d, "bin")
            os.makedirs(vmd)
            os.makedirs(secrets)
            os.makedirs(mock_bin)

            with open(os.path.join(secrets, "bluebubbles-password"), "w", encoding="utf-8") as f:
                f.write("test-pw\n")
            with open(os.path.join(secrets, "guest_ssh_ed25519"), "w", encoding="utf-8") as f:
                f.write("dummy-key\n")

            live_addr_file = os.path.join(d, "live-addr")
            event_log = os.path.join(d, "events.log")
            box_conf = os.path.join(d, "box.conf")
            ping_state = {"fail_left": 0}
            lock = threading.Lock()

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def _send(self, code, payload):
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    path = urllib.parse.urlsplit(self.path).path
                    if path == "/api/v1/ping":
                        with lock:
                            if ping_state["fail_left"] > 0:
                                ping_state["fail_left"] -= 1
                                with open(event_log, "a", encoding="utf-8") as f:
                                    f.write("ping:503\n")
                                self._send(503, {"status": 503, "message": "Booting"})
                                return
                            with open(event_log, "a", encoding="utf-8") as f:
                                f.write("ping:200\n")
                        self._send(200, {"status": 200, "message": "Success", "data": "pong"})
                        return
                    if path == "/api/v1/server/info":
                        addr = open(live_addr_file, encoding="utf-8").read().strip()
                        data = {"server_version": "1.9.12"}
                        if addr != "__OMIT__":
                            data["server_address"] = addr
                        self._send(200, {"status": 200, "message": "Success", "data": data})
                        return
                    self._send(404, {"status": 404})

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()

            vm_name = f"imessage-box-sync-{os.getpid()}"
            dummy_vm = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)", "-name", vm_name, "-dummy"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                with open(os.path.join(vmd, "qemu.pid"), "w", encoding="utf-8") as f:
                    f.write(f"{dummy_vm.pid}\n")
                target_url = "https://new.example.ts.net"
                with open(box_conf, "w", encoding="utf-8") as f:
                    f.write(
                        f'VM_NAME="{vm_name}"\n'
                        f'STATE_DIR="{state_dir}"\n'
                        f'BIND_ADDR="127.0.0.1"\n'
                        f'BB_PORT="{srv.server_port}"\n'
                        f'SSH_PORT="22298"\n'
                        f'SERVER_URL="{target_url}"\n'
                    )

                sleep_stub = os.path.join(mock_bin, "sleep")
                with open(sleep_stub, "w", encoding="utf-8") as f:
                    f.write("#!/usr/bin/env bash\nexit 0\n")
                os.chmod(sleep_stub, 0o755)

                ssh_stub = os.path.join(mock_bin, "ssh")
                with open(ssh_stub, "w", encoding="utf-8") as f:
                    f.write(
                        "#!/usr/bin/env bash\n"
                        "set -euo pipefail\n"
                        "last=\"${!#}\"\n"
                        "printf 'ssh:%s\\n' \"$last\" >> \"${EVENT_LOG:?}\"\n"
                        "if [[ \"$last\" == true ]]; then exit 0; fi\n"
                        "cat >/dev/null\n"
                        "if [[ -n \"${POST_UPDATE_ADDR:-}\" ]]; then\n"
                        "  printf '%s\\n' \"$POST_UPDATE_ADDR\" > \"${LIVE_ADDR_FILE:?}\"\n"
                        "fi\n"
                        "exit 10\n"
                    )
                os.chmod(ssh_stub, 0o755)

                base_env = {
                    k: v for k, v in os.environ.items()
                    if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
                }
                base_env.update({
                    "PATH": f"{mock_bin}:{os.environ['PATH']}",
                    "BOX_CONF": box_conf,
                    "STATE_DIR": state_dir,
                    "EVENT_LOG": event_log,
                    "LIVE_ADDR_FILE": live_addr_file,
                })

                def run_sync(fail_pings, init_addr, post_addr):
                    with lock:
                        ping_state["fail_left"] = fail_pings
                    open(event_log, "w", encoding="utf-8").close()
                    with open(live_addr_file, "w", encoding="utf-8") as f:
                        f.write(init_addr + "\n")
                    return subprocess.run(
                        ["bash", "-c", 'set -euo pipefail; . ./lib/common.sh; sync_guest_server_address 10'],
                        cwd=REPO,
                        env={**base_env, "POST_UPDATE_ADDR": post_addr},
                        capture_output=True,
                        text=True,
                    )

                # Waits for BlueBubbles ping before touching SSH, then verifies updated server_address.
                r_ok = run_sync(2, "http://127.0.0.1:1234", target_url)
                self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
                events = open(event_log, encoding="utf-8").read().splitlines()
                first_ssh = next(i for i, e in enumerate(events) if e.startswith("ssh:"))
                self.assertEqual(events[:3], ["ping:503", "ping:503", "ping:200"])
                self.assertGreater(first_ssh, 2)

                # Fails if BlueBubbles keeps reporting the stale server_address after restart.
                r_stale = run_sync(0, "http://127.0.0.1:1234", "http://127.0.0.1:1234")
                self.assertNotEqual(r_stale.returncode, 0, r_stale.stdout + r_stale.stderr)
                self.assertIn("http://127.0.0.1:1234", r_stale.stderr)

                # Succeeds when server/info omits server_address.
                r_omit = run_sync(0, "__OMIT__", "__OMIT__")
                self.assertEqual(r_omit.returncode, 0, r_omit.stdout + r_omit.stderr)
            finally:
                dummy_vm.terminate()
                dummy_vm.wait(timeout=3)
                srv.shutdown()
                srv.server_close()

    def test_vm_lifecycle_restart_reset_and_apply_config(self):
        """restart, reset and apply-config respect systemd ownership, polkit and stopped/manual VMs."""
        with tempfile.TemporaryDirectory() as d:
            state_dir = os.path.join(d, "state")
            vmd = os.path.join(state_dir, "vm")
            mock_bin = os.path.join(d, "bin")
            nosys_bin = os.path.join(d, "nosys-bin")
            log_file = os.path.join(d, "actions.log")
            box_conf = os.path.join(d, "box.conf")
            os.makedirs(vmd)
            os.makedirs(mock_bin)
            os.makedirs(nosys_bin)

            vm_name = f"imbox-lifecycle-{os.getpid()}"
            with open(box_conf, "w", encoding="utf-8") as f:
                f.write(f'VM_NAME="{vm_name}"\nSTATE_DIR="{state_dir}"\nRAM_MB=3072\n')
            with open(os.path.join(vmd, "base.qcow2"), "w", encoding="utf-8") as f:
                f.write("base")
            with open(os.path.join(vmd, "OVMF_VARS.base.fd"), "w", encoding="utf-8") as f:
                f.write("base-nvram")

            def write_exe(directory, name, content):
                path = os.path.join(directory, name)
                with open(path, "w", encoding="utf-8") as f:
                    f.write("#!/usr/bin/env bash\n" + content)
                os.chmod(path, 0o755)

            write_exe(
                mock_bin,
                "systemctl",
                f'case "$*" in\n'
                f'  is-active\\ *) [[ "${{MOCK_ACTIVE:-0}}" == 1 ]] && exit 0 || exit 3 ;;\n'
                f'  is-enabled\\ *) [[ "${{MOCK_ENABLED:-0}}" == 1 ]] && exit 0 || exit 1 ;;\n'
                f'  --no-ask-password\\ restart\\ *)\n'
                f'    echo "sc:$*" >> "{log_file}"\n'
                f'    case "${{MOCK_POLKIT:-deny}}" in\n'
                f'      allow) exit 0 ;;\n'
                f'      deny) echo "Failed to restart {vm_name}.service: Interactive authentication required." >&2; exit 1 ;;\n'
                f'      jobfail) echo "Job for {vm_name}.service failed." >&2; exit 1 ;;\n'
                f'    esac\n'
                f'    ;;\n'
                f'  *) echo "sc:$*" >> "{log_file}"; exit 0 ;;\n'
                f'esac\n',
            )
            write_exe(mock_bin, "sudo", f'echo "sudo:$*" >> "{log_file}"\nexit 0\n')
            write_exe(mock_bin, "qemu-system-x86_64", f'echo "qemu:$*" >> "{log_file}"\nexit 0\n')
            write_exe(
                mock_bin,
                "qemu-img",
                'out="${@: -1}"\necho "reset-disk" > "$out"\nexit 0\n',
            )

            write_exe(nosys_bin, "sudo", f'echo "sudo:$*" >> "{log_file}"\nexit 0\n')
            for sys_dir in ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
                if not os.path.isdir(sys_dir):
                    continue
                for entry in os.scandir(sys_dir):
                    if entry.name == "systemctl":
                        continue
                    dst = os.path.join(nosys_bin, entry.name)
                    if not os.path.lexists(dst):
                        os.symlink(entry.path, dst)

            vm_sh = os.path.join(REPO, "vm.sh")
            base_env = {
                **os.environ,
                "PATH": f"{mock_bin}:{os.environ['PATH']}",
                "BOX_CONF": box_conf,
                "STATE_DIR": state_dir,
            }

            def run_vm(args, **extra):
                if os.path.exists(log_file):
                    os.remove(log_file)
                env = {**base_env, **extra}
                res = subprocess.run([vm_sh, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
                acts = open(log_file, encoding="utf-8").read().splitlines() if os.path.exists(log_file) else []
                return res, acts

            # 1. restart routes active-but-disabled units through systemd and honors polkit before sudo.
            if os.geteuid() != 0:
                res, acts = run_vm(["restart"], MOCK_ACTIVE="1", MOCK_ENABLED="0", MOCK_POLKIT="allow")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(acts, [f"sc:--no-ask-password restart {vm_name}.service"])

                res, acts = run_vm(["restart"], MOCK_ACTIVE="1", MOCK_ENABLED="0", MOCK_POLKIT="deny")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(
                    acts,
                    [f"sc:--no-ask-password restart {vm_name}.service", f"sudo:systemctl restart {vm_name}.service"],
                )

                res, acts = run_vm(["restart"], MOCK_ACTIVE="1", MOCK_ENABLED="0", MOCK_POLKIT="jobfail")
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(acts, [f"sc:--no-ask-password restart {vm_name}.service"])

            # 2. reset keeps stopped manual and stopped systemd VMs stopped, and restarts active systemd VMs.
            for active, enabled, expected_acts in (
                ("0", "0", []),
                ("0", "1", []),
                (
                    "1",
                    "1",
                    [f"sudo:systemctl stop {vm_name}.service", f"sudo:systemctl start {vm_name}.service"]
                    if os.geteuid() != 0
                    else [f"sc:stop {vm_name}.service", f"sc:start {vm_name}.service"],
                ),
            ):
                with open(os.path.join(vmd, "OVMF_VARS.fd"), "w", encoding="utf-8") as f:
                    f.write("dirty")
                res, acts = run_vm(["reset"], MOCK_ACTIVE=active, MOCK_ENABLED=enabled)
                self.assertEqual(res.returncode, 0, res.stderr)
                with open(os.path.join(vmd, "OVMF_VARS.fd"), encoding="utf-8") as f:
                    self.assertEqual(f.read(), "base-nvram")
                self.assertEqual(acts, expected_acts)

            # 3. apply-config succeeds without sudo on --no-service and non-systemd hosts.
            apply_extra = {"ALLOW_ROOT": "1"} if os.geteuid() == 0 else {}
            res, acts = run_vm(["apply-config"], MOCK_ACTIVE="0", MOCK_ENABLED="0", **apply_extra)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(acts, [])

            res, acts = run_vm(["apply-config"], PATH=nosys_bin, **apply_extra)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(acts, [])


if __name__ == "__main__":
    unittest.main()
