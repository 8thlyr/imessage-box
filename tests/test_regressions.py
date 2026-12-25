#!/usr/bin/env python3
"""Behavioral regression tests guarding against failures seen in real imessage-box installs."""
import fcntl
import http.server
import os
import shutil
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

            # Invalid unit/cgroup limits and unit names must be rejected before rendering or installing.
            for bad_kv in (
                "VM_NAME='bad name'",
                "VM_NAME='bad@name'",
                "VM_NAME='-bad'",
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
