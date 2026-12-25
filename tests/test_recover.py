#!/usr/bin/env python3
"""Behavioral edge-case tests for recover.sh using deterministic stubs (stdlib only)."""
import fcntl, os, shlex, subprocess, tempfile, unittest
from pathlib import Path

RECOVER = str(Path(__file__).resolve().parents[1] / "recover.sh")
UNINSTALL = str(Path(__file__).resolve().parents[1] / "uninstall.sh")

STUBS = {
    "curl": """#!/usr/bin/env bash
case "${STUB_CURL:-ok}" in
  ok) [[ "$*" == */server/info* ]] && printf '{"data":{"detected_imessage":"a@b.com"}}\\n200' || printf '{"data":"pong"}\\n200' ;;
  loggedout) [[ "$*" == */server/info* ]] && printf '{"data":{"detected_imessage":null}}\\n200' || printf '{"data":"pong"}\\n200' ;;
  401) printf '{"status":401}\\n401' ;;
  down) exit 7 ;;
esac""",
    "ss": """#!/usr/bin/env bash
case "${STUB_SS:-vm}" in
  vm) echo "LISTEN 0 128 127.0.0.1:1234 0.0.0.0:* users:((\\"qemu\\",pid=${STUB_VM_PID:-0},fd=9))" ;;
  none) ;;
  *) echo 'LISTEN 0 128 127.0.0.1:1234 0.0.0.0:* users:(("nginx",pid=999999,fd=3))' ;;
esac""",
    "ip": '#!/usr/bin/env bash\n[[ "${STUB_IP:-ok}" == ok ]] && echo "2: eth0 inet 100.64.0.9/32 scope global eth0" || true',
    "ssh": """#!/usr/bin/env bash
[[ "$*" == *"bash -s"* ]] && { echo ssh-bb-restart >> "$STUB_LOG"; exit 0; }
case "${STUB_SSH:-down}" in
  down) echo PROBE_DOWN ;; up) echo PROBE_UP ;;
  auth) echo "Permission denied (publickey)." >&2; exit 255 ;;
  hung) echo "Connection timed out" >&2; exit 255 ;;
esac""",
    "systemctl": """#!/usr/bin/env bash
if [[ "$1" == --user ]]; then
  [[ "$2" == cat ]] && { [[ -f "$XDG_CONFIG_HOME/systemd/user/$3" ]] && exit 0 || exit 1; }
  [[ "$2" == is-enabled ]] && { echo enabled; exit 0; }; [[ "$2" == is-active ]] && { echo active; exit 0; }
  echo "user:$*" >> "$STUB_LOG"; exit 0
fi
[[ "${STUB_SVC:-none}" == none ]] && exit 1
case "$*" in
  cat\\ *) exit 0 ;; is-enabled\\ *) echo "${STUB_SVC%%:*}" ;; is-active\\ *) echo "${STUB_SVC#*:}" ;;
  --no-ask-password\\ restart\\ *) [[ "${STUB_POLKIT:-deny}" == allow ]] && { echo "polkit:$3" >> "$STUB_LOG"; exit 0; } || { echo "Interactive authentication required." >&2; exit 1; } ;;
esac""",
    "sudo": '#!/usr/bin/env bash\necho "sudo:$*" >> "$STUB_LOG"\nexit "${SUDO_RC:-0}"',
    "fake-vm.sh": '#!/usr/bin/env bash\necho "vm:$1" >> "$STUB_LOG"\n[[ "$1" == start ]] && { python3 -c "import signal; signal.pause()" >/dev/null 2>&1 </dev/null & echo $! > "$STUB_DPID"; } || true',
}

class TestRecover(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(); self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.state, self.bin, self.log = self.root / "state", self.root / "bin", self.root / "actions.log"
        for sub in (self.state / "vm", self.state / "secrets", self.bin): sub.mkdir(parents=True)
        (self.state / "vm" / "disk.qcow2").write_text("")
        (self.state / "secrets" / "bluebubbles-password").write_text("secret-pw\n")
        (self.state / "secrets" / "guest_ssh_ed25519").write_text("dummy-key\n")
        for name, body in STUBS.items():
            p = self.bin / name; p.write_text(body + "\n"); p.chmod(0o755)
        self.vm_proc = None

    def spawn_vm(self):
        p = subprocess.Popen(["python3", "-c", "import signal; signal.pause()", "-name", "imessage-box", "x"])
        self.addCleanup(lambda: (p.terminate(), p.wait()))
        self.vm_proc = p
        (self.state / "vm" / "qemu.pid").write_text(f"{p.pid}\n")

    def run_rec(self, *args, now=1000, **extra):
        env = {
            **os.environ, "PATH": f"{self.bin}:{os.environ.get('PATH', '')}", "BOX_CONF": os.devnull,
            "STATE_DIR": str(self.state), "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "RECOVER_NOW": str(now), "RECOVER_VM_SH": str(self.bin / "fake-vm.sh"),
            "STUB_LOG": str(self.log), "STUB_DPID": str(self.root / "dpid"),
            "STUB_VM_PID": str(self.vm_proc.pid if self.vm_proc else 0), **extra,
        }
        res = subprocess.run([RECOVER, *args], env=env, capture_output=True, text=True)
        return res, (self.log.read_text().splitlines() if self.log.exists() else [])

    def test_never_restarts_stopped_logged_out_bad_creds_or_port_faults(self):
        self.assertEqual(self.run_rec("check")[0].returncode, 0)
        self.assertEqual(self.run_rec("check", STUB_SVC="enabled:inactive")[0].returncode, 0)
        self.spawn_vm()
        r_out, _ = self.run_rec("check", STUB_CURL="loggedout")
        self.assertEqual(r_out.returncode, 3)
        self.assertIn("./signin.sh", r_out.stderr)
        r_st, _ = self.run_rec("status", STUB_CURL="loggedout")
        self.assertEqual(r_st.returncode, 0)
        self.assertIn("last error", r_st.stdout)
        self.assertIn("./signin.sh", r_st.stdout)
        self.assertEqual(self.run_rec("check", STUB_CURL="ok")[0].returncode, 0)
        r_st_ok, _ = self.run_rec("status", STUB_CURL="ok")
        self.assertNotIn("last error", r_st_ok.stdout)
        self.assertNotIn("WARN:", r_st_ok.stdout)
        self.assertEqual(self.run_rec("check", STUB_CURL="401")[0].returncode, 3)
        self.assertEqual(self.run_rec("check", STUB_CURL="down", STUB_SS="other")[0].returncode, 3)
        self.assertEqual(self.run_rec("check", STUB_CURL="down", BIND_ADDR="100.64.0.9", STUB_IP="miss")[0].returncode, 3)
        fast = {"RECOVER_FAIL_THRESHOLD": "1", "RECOVER_MIN_OUTAGE_S": "0", "STUB_CURL": "down"}
        self.assertEqual(self.run_rec("check", STUB_SSH="up", **fast)[0].returncode, 3)
        self.assertEqual(self.run_rec("check", STUB_SSH="auth", **fast)[0].returncode, 3)
        self.assertFalse(self.log.exists())

    def test_sustained_keepalive_grace_ssh_escalate_cooldown_budget_fd_close(self):
        self.spawn_vm()
        base = {"STUB_CURL": "down", "STUB_SSH": "down", "RECOVER_BUDGET_MAX": "2"}
        for t in (1000, 1060, 1120):
            self.assertEqual(self.run_rec("check", now=t, **base)[1], [])
        self.assertEqual(self.run_rec("check", now=1180, **base)[1], ["ssh-bb-restart"])
        self.assertEqual(self.run_rec("check", now=1300, **base)[1], ["ssh-bb-restart"])
        self.assertEqual(self.run_rec("check", now=1480, **base)[1], ["ssh-bb-restart", "vm:stop", "vm:start"])
        dpid = int((self.root / "dpid").read_text().strip())
        self.addCleanup(lambda: os.kill(dpid, 15) if os.path.exists(f"/proc/{dpid}") else None)
        with open(self.state / "install.lock", "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lf, fcntl.LOCK_UN)
        for t in (1800, 1860, 1920):
            self.assertEqual(self.run_rec("check", now=t, **base)[0].returncode, 0)
        r, acts = self.run_rec("check", now=1980, **base)
        self.assertEqual((r.returncode, acts), (3, ["ssh-bb-restart", "vm:stop", "vm:start"]))

    def test_lock_skips_maintenance_and_hung_guest_systemd_escalation(self):
        self.spawn_vm()
        conf = self.root / "box.conf"
        conf.write_text("RECOVER_FAIL_THRESHOLD=1\nRECOVER_MIN_OUTAGE_S=0\n")
        env = {"BOX_CONF": str(conf), "STUB_CURL": "down", "STUB_SSH": "hung", "STUB_SVC": "enabled:active"}
        with open(self.state / "install.lock", "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_rec("check", **env)[1], [])
        self.assertEqual(self.run_rec("check", **env)[1], ["sudo:-n systemctl restart imessage-box.service"])
        self.assertEqual(self.run_rec("check", now=1400, STUB_POLKIT="allow", **env)[1][-1], "polkit:imessage-box.service")
        # A failed vm-restart keeps escalation, records last error in status, and clears on success.
        self.log.unlink()
        esc = dict(env, STUB_SSH="down", RECOVER_COOLDOWN_S="300", RECOVER_BUDGET_MAX="5")
        self.assertEqual(self.run_rec("check", now=2000, **esc)[1], ["ssh-bb-restart"])
        self.assertEqual(self.run_rec("check", now=2300, SUDO_RC="1", **esc)[0].returncode, 1)
        r_st, _ = self.run_rec("status", now=2305, **esc)
        self.assertEqual(r_st.returncode, 0)
        self.assertIn("last error", r_st.stdout)
        self.assertIn("./recover.sh privilege", r_st.stdout)
        r_esc, acts_esc = self.run_rec("check", now=2600, STUB_POLKIT="allow", **esc)
        self.assertEqual((r_esc.returncode, acts_esc[-1]), (0, "polkit:imessage-box.service"))
        r_st2, _ = self.run_rec("status", now=2605, **esc)
        self.assertNotIn("last error", r_st2.stdout)

    def test_unit_persists_relative_spaced_paths_and_env_vm_name(self):
        work = self.root / "my box work"
        work.mkdir()
        conf = work / "my box.conf"
        conf.write_text('BB_PORT=19234\nRECOVER_FAIL_THRESHOLD=2\n')
        rel_state = work / "my state"
        (rel_state / "vm").mkdir(parents=True)
        (rel_state / "secrets").mkdir(parents=True)
        (rel_state / "vm" / "disk.qcow2").write_text("")
        (rel_state / "secrets" / "bluebubbles-password").write_text("pw\n")

        env = {
            **os.environ, "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "BOX_CONF": "./my box.conf", "STATE_DIR": "./my state",
            "VM_NAME": "imfield-unit-1", "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "STUB_LOG": str(self.log),
        }
        r_bad = subprocess.run([RECOVER, "enable"], env={**env, "BOX_CONF": os.devnull, "RECOVER_FAIL_THRESHOLD": "abc"},
                               cwd=str(work), capture_output=True, text=True)
        self.assertNotEqual(r_bad.returncode, 0)

        r_en = subprocess.run([RECOVER, "enable", "--interval", "45"], env=env,
                              cwd=str(work), capture_output=True, text=True)
        self.assertEqual(r_en.returncode, 0, r_en.stderr)
        svc = self.root / "xdg" / "systemd" / "user" / "imfield-unit-1-recover.service"
        self.assertTrue(svc.is_file())

        # Simulate systemd invoking the generated unit from / with a minimal environment.
        unit_env = {"PATH": env["PATH"], "HOME": str(self.root), "STUB_LOG": str(self.log)}
        exec_cmd = None
        for line in svc.read_text().splitlines():
            if line.startswith("Environment="):
                for tok in shlex.split(line[len("Environment="):]):
                    k, v = tok.split("=", 1)
                    unit_env[k] = v
            elif line.startswith("ExecStart="):
                exec_cmd = shlex.split(line[len("ExecStart="):])
        self.assertEqual(unit_env.get("BOX_CONF"), str(conf))
        self.assertEqual(unit_env.get("STATE_DIR"), str(rel_state))
        self.assertEqual(unit_env.get("VM_NAME"), "imfield-unit-1")
        r_run = subprocess.run(exec_cmd, env=unit_env, cwd="/", capture_output=True, text=True)
        self.assertEqual(r_run.returncode, 0, r_run.stderr)
        self.assertIn("VM imfield-unit-1 is stopped", r_run.stderr)


    def test_guest_probe_checks_server_info_not_only_ping(self):
        self.spawn_vm()
        (self.root / "Library" / "Application Support").mkdir(parents=True)
        (self.root / "Library" / "Application Support" / "imessage-box-bb.pw").write_text("pw\n")
        (self.bin / "ssh").write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"bash -s"* ]]; then echo ssh-bb-restart >> "$STUB_LOG"; exit 0; fi\n'
            'last="${@: -1}"\nSTUB_IN_GUEST=1 bash -c "$last"\n'
        )
        (self.bin / "ssh").chmod(0o755)
        (self.bin / "curl").write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == */server/info* ]]; then printf \'{"error":"db"}\\n500\'; '
            'else printf \'{"data":"pong"}\\n200\'; fi\n'
        )
        (self.bin / "curl").chmod(0o755)
        r, acts = self.run_rec("check", now=1000, HOME=str(self.root),
                               RECOVER_FAIL_THRESHOLD="1", RECOVER_MIN_OUTAGE_S="0")
        self.assertEqual((r.returncode, acts), (0, ["ssh-bb-restart"]))

    def test_disable_and_uninstall_succeed_without_user_dbus_and_clean_orphan_service(self):
        vm = "imfield-uninst-test-1"
        env = dict(VM_NAME=vm, HOME=str(self.root / "home"), CACHE_DIR=str(self.root / "missing-cache"))
        (self.root / "home").mkdir(exist_ok=True)
        self.assertEqual(self.run_rec("enable", **env)[0].returncode, 0)
        udir = self.root / "xdg" / "systemd" / "user"
        wants = udir / "timers.target.wants"
        wants.mkdir(parents=True, exist_ok=True)
        (wants / f"{vm}-recover.timer").symlink_to(udir / f"{vm}-recover.timer")
        (self.bin / "systemctl").write_text('#!/usr/bin/env bash\necho "No bus" >&2; exit 1\n')
        (self.bin / "systemctl").chmod(0o755)
        self.assertEqual(self.run_rec("disable", **env)[0].returncode, 0)
        self.assertFalse((udir / f"{vm}-recover.timer").exists())
        self.assertFalse((udir / f"{vm}-recover.service").exists())
        self.assertFalse((wants / f"{vm}-recover.timer").is_symlink())

        # Orphan generated .service without .timer is still cleaned up by uninstall.sh --yes.
        (udir / f"{vm}-recover.service").write_text("# Generated by imessage-box recover.sh\n[Unit]\n")
        u_env = {
            **os.environ, "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "BOX_CONF": os.devnull, "STATE_DIR": str(self.state),
            "XDG_CONFIG_HOME": str(self.root / "xdg"), "STUB_LOG": str(self.log), **env,
        }
        r_un = subprocess.run([UNINSTALL, "--yes"], env=u_env, capture_output=True, text=True)
        self.assertEqual(r_un.returncode, 0, r_un.stderr)
        self.assertFalse((udir / f"{vm}-recover.service").exists())
        self.assertFalse(self.state.exists())

    def test_enable_warns_without_systemd_restart_permission(self):
        (self.bin / "pkcheck").write_text("#!/usr/bin/env bash\nexit 2\n")
        (self.bin / "pkcheck").chmod(0o755)
        r_warn, _ = self.run_rec("enable", STUB_SVC="enabled:active", SUDO_RC="1")
        self.assertEqual(r_warn.returncode, 0)
        self.assertIn("./recover.sh privilege", r_warn.stderr)
        (self.bin / "sudo").write_text(
            '#!/usr/bin/env bash\n'
            '[[ "$*" == "-n -l" ]] && { echo "    (root) NOPASSWD: /usr/bin/systemctl restart imessage-box.service"; exit 0; }\n'
            'exit 0\n'
        )
        (self.bin / "sudo").chmod(0o755)
        r_ok, _ = self.run_rec("enable", STUB_SVC="enabled:active")
        self.assertEqual(r_ok.returncode, 0)
        self.assertNotIn("./recover.sh privilege", r_ok.stderr)

    def test_manual_crash_recovers_while_intentional_stop_stays_stopped(self):
        (self.state / "vm" / "manual-running").write_text("2026-01-01T00:00:00Z\n")
        fast = {"RECOVER_FAIL_THRESHOLD": "1", "RECOVER_MIN_OUTAGE_S": "0", "STUB_SS": "none"}
        r_crash, acts = self.run_rec("check", now=1000, **fast)
        self.assertEqual((r_crash.returncode, acts), (0, ["vm:stop", "vm:start"]))
        dpid = int((self.root / "dpid").read_text().strip())
        self.addCleanup(lambda: os.kill(dpid, 15) if os.path.exists(f"/proc/{dpid}") else None)

        self.log.unlink()
        (self.state / "vm" / "manual-running").unlink()
        (self.state / "vm" / "manual-stopped").write_text("2026-01-01T00:05:00Z\n")
        r_stop, acts_stop = self.run_rec("check", now=2000, **fast)
        self.assertEqual((r_stop.returncode, acts_stop), (0, []))
        self.assertIn("intentionally stopped VM", r_stop.stderr)

    def test_full_host_and_guest_disks_report_cleanly_without_restart(self):
        self.spawn_vm()
        fast = {"RECOVER_FAIL_THRESHOLD": "1", "RECOVER_MIN_OUTAGE_S": "0", "STUB_CURL": "down"}
        # Full host disk
        (self.bin / "df").write_text(
            '#!/usr/bin/env bash\n'
            'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n/dev/x 1024 1024 0 100%% /\\n"\n'
        )
        (self.bin / "df").chmod(0o755)
        r_host, acts_host = self.run_rec("check", now=1000, **fast)
        self.assertEqual((r_host.returncode, acts_host), (3, []))
        self.assertNotIn("Traceback", r_host.stderr)
        self.assertIn("vm.sh compact", r_host.stderr)

        # Full guest disk (restore host df, stub guest df inside SSH)
        (self.bin / "df").unlink()
        guest_bin = self.root / "guest-bin"
        guest_bin.mkdir()
        (guest_bin / "df").write_text(
            '#!/usr/bin/env bash\n'
            'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n/dev/disk3s5 67108864 67108864 0 100%% /\\n"\n'
        )
        (guest_bin / "df").chmod(0o755)
        (self.bin / "ssh").write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *"bash -s"* ]]; then echo ssh-bb-restart >> "$STUB_LOG"; exit 0; fi\n'
            'last="${@: -1}"\n'
            f'PATH="{guest_bin}:$PATH" bash -c "$last"\n'
        )
        (self.bin / "ssh").chmod(0o755)
        r_guest, acts_guest = self.run_rec("check", now=2000, **fast)
        self.assertEqual((r_guest.returncode, acts_guest), (3, []))
        self.assertNotIn("Traceback", r_guest.stderr)
        self.assertIn("vm.sh ssh", r_guest.stderr)

        # Full guest disk while BlueBubbles still answers HTTP 200
        r_guest_up, acts_guest_up = self.run_rec("check", now=2100, STUB_CURL="ok")
        self.assertEqual((r_guest_up.returncode, acts_guest_up), (3, []))
        self.assertNotIn("Traceback", r_guest_up.stderr)
        self.assertIn("vm.sh ssh", r_guest_up.stderr)
        r_st, _ = self.run_rec("status", now=2105, STUB_CURL="ok")
        self.assertEqual(r_st.returncode, 0)
        self.assertIn("guest disk", r_st.stdout)
        self.assertIn("last error", r_st.stdout)


if __name__ == "__main__":
    unittest.main()
