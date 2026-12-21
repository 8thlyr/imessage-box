#!/usr/bin/env python3
"""Behavioral edge-case tests for recover.sh using deterministic stubs (stdlib only)."""
import fcntl, json, os, select, shlex, subprocess, tempfile, time, unittest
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
    "sudo": '#!/usr/bin/env bash\necho "sudo:$*" >> "$STUB_LOG"',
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
        self.assertEqual(self.run_rec("check", STUB_CURL="loggedout")[0].returncode, 0)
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

    def test_failed_actions_still_count_against_budget(self):
        self.spawn_vm()
        (self.bin / "sudo").write_text("#!/bin/sh\nexit 1\n")
        env = dict(RECOVER_FAIL_THRESHOLD="1", RECOVER_MIN_OUTAGE_S="0", RECOVER_BUDGET_MAX="1",
                   STUB_CURL="down", STUB_SSH="hung", STUB_SVC="enabled:active")
        self.assertEqual(self.run_rec("check", **env)[0].returncode, 1)
        result, actions = self.run_rec("check", now=1400, STUB_POLKIT="allow", **env)
        self.assertEqual((result.returncode, actions), (3, []))

    def test_watch_dry_run_and_user_timer_enable_disable(self):
        self.assertEqual(self.run_rec("watch", "--max-runs", "1", "--dry-run")[0].returncode, 0)
        self.assertEqual(self.run_rec("enable", "--interval", "90")[0].returncode, 0)
        udir = self.root / "xdg" / "systemd" / "user"
        self.assertTrue((udir / "imessage-box-recover.timer").is_file() and (udir / "imessage-box-recover.service").is_file())
        self.assertIn("enabled, active", self.run_rec("status")[0].stdout)
        self.assertEqual(self.run_rec("disable")[0].returncode, 0)
        self.assertFalse((udir / "imessage-box-recover.timer").exists())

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

    def test_watch_sigterm_exits_promptly_without_orphan_sleep(self):
        fifo = self.root / "sleep.fifo"
        os.mkfifo(fifo)
        sleep_stub = self.bin / "sleep"
        sleep_stub.write_text(
            f'#!/usr/bin/env bash\necho $$ > {shlex.quote(str(fifo))}\nexec /usr/bin/sleep "$@"\n'
        )
        sleep_stub.chmod(0o755)
        env = {
            **os.environ, "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "BOX_CONF": os.devnull, "STATE_DIR": str(self.state),
            "XDG_CONFIG_HOME": str(self.root / "xdg"), "STUB_LOG": str(self.log),
        }
        fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        try:
            p = subprocess.Popen([RECOVER, "watch", "--interval", "30", "--dry-run"],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            rdy, _, _ = select.select([fd], [], [], 5.0)
            self.assertTrue(rdy, "watch did not enter sleep")
            sleep_pid = int(os.read(fd, 64).decode().strip())
        finally:
            os.close(fd)
        t0 = time.monotonic()
        p.terminate()
        _, err = p.communicate(timeout=3)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertIn("watch stopped after", err)
        with self.assertRaises(ProcessLookupError):
            os.kill(sleep_pid, 0)

    def test_manual_failed_vm_restart_recovers_after_cooldown_not_abandoned(self):
        self.spawn_vm()
        (self.bin / "fake-vm.sh").write_text(
            '#!/usr/bin/env bash\necho "vm:$1" >> "$STUB_LOG"\n'
            'if [[ "$1" == stop && -n "${KILL_PID:-}" ]]; then kill "$KILL_PID" 2>/dev/null || true; exit 0; fi\n'
            'if [[ "$1" == start ]]; then [[ "${START_OK:-0}" == 1 ]] && exit 0 || exit 1; fi\n'
        )
        (self.bin / "fake-vm.sh").chmod(0o755)
        base = dict(STUB_CURL="down", STUB_SSH="down", RECOVER_FAIL_THRESHOLD="1",
                    RECOVER_MIN_OUTAGE_S="0", RECOVER_BB_MAX_ATTEMPTS="0", RECOVER_COOLDOWN_S="300")
        r1, acts1 = self.run_rec("check", now=1000, KILL_PID=str(self.vm_proc.pid), START_OK="0", **base)
        self.vm_proc.wait(timeout=3)
        self.assertEqual((r1.returncode, acts1), (1, ["vm:stop", "vm:start"]))
        # During cooldown: does not abandon or tight-loop.
        r2, acts2 = self.run_rec("check", now=1100, START_OK="1", STUB_SS="none", **base)
        self.assertEqual((r2.returncode, acts2), (0, ["vm:stop", "vm:start"]))
        self.assertIn("manual VM restart incomplete", self.run_rec("status", now=1100)[0].stdout)
        # After cooldown: retries manual VM start and clears pending flag.
        r3, acts3 = self.run_rec("check", now=1300, START_OK="1", STUB_SS="none", **base)
        self.assertEqual((r3.returncode, acts3), (0, ["vm:stop", "vm:start", "vm:stop", "vm:start"]))
        self.assertNotIn("manual VM restart incomplete", self.run_rec("status", now=1300)[0].stdout)

    def test_failed_vm_restart_keeps_escalation_and_active_dead_vm_recovers(self):
        self.spawn_vm()
        (self.bin / "sudo").write_text('#!/usr/bin/env bash\necho "sudo:$*" >> "$STUB_LOG"\nexit "${SUDO_RC:-1}"\n')
        (self.bin / "sudo").chmod(0o755)
        env = dict(STUB_CURL="down", STUB_SSH="down", STUB_SVC="enabled:active",
                   RECOVER_FAIL_THRESHOLD="1", RECOVER_MIN_OUTAGE_S="0",
                   RECOVER_COOLDOWN_S="300", RECOVER_BUDGET_MAX="3")
        # Attempt 1: bb-restart succeeds -> bb_recover_attempts=1.
        self.assertEqual(self.run_rec("check", now=1000, **env)[1], ["ssh-bb-restart"])
        # Attempt 2: vm-restart fails -> must stay escalated (not regress to bb-restart).
        self.assertEqual(self.run_rec("check", now=1300, SUDO_RC="1", **env)[0].returncode, 1)
        # Attempt 3: after cooldown, retries vm-restart (not bb-restart).
        r3, acts3 = self.run_rec("check", now=1600, STUB_POLKIT="allow", **env)
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(acts3[-1], "polkit:imessage-box.service")

        # Dead VM pid while systemd service still reports enabled:active -> recovers after sustained outage.
        self.vm_proc.terminate()
        self.vm_proc.wait(timeout=3)
        self.assertEqual(self.run_rec("reset", now=2000)[0].returncode, 0)
        dead_env = dict(STUB_SVC="enabled:active", STUB_SS="none", STUB_POLKIT="allow",
                        RECOVER_FAIL_THRESHOLD="2", RECOVER_MIN_OUTAGE_S="60")
        self.assertEqual(self.run_rec("check", now=2000, **dead_env)[1], acts3)
        r_dead, acts_dead = self.run_rec("check", now=2060, **dead_env)
        self.assertEqual(r_dead.returncode, 0)
        self.assertEqual(len(acts_dead), len(acts3) + 1)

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

    def test_corrupt_state_types_and_bad_timeouts_handled_safely(self):
        (self.state / "recover").mkdir(parents=True, exist_ok=True)
        (self.state / "recover" / "state.json").write_text(
            json.dumps({"consecutive_failures": "oops", "first_failure_at": None, "actions": [{"at": True}]})
        )
        r_st, _ = self.run_rec("status")
        self.assertEqual(r_st.returncode, 0, r_st.stderr)
        self.assertIn("failures     0/3", r_st.stdout)
        self.assertNotEqual(self.run_rec("check", RECOVER_HTTP_TIMEOUT="abc")[0].returncode, 0)
        self.assertNotEqual(self.run_rec("check", RECOVER_SSH_TIMEOUT="0")[0].returncode, 0)


if __name__ == "__main__":
    unittest.main()
