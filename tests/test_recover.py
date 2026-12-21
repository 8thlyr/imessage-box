#!/usr/bin/env python3
"""Behavioral edge-case tests for recover.sh using deterministic stubs (stdlib only)."""
import fcntl, os, subprocess, tempfile, unittest
from pathlib import Path

RECOVER = str(Path(__file__).resolve().parents[1] / "recover.sh")

STUBS = {
    "curl": """#!/usr/bin/env bash
case "${STUB_CURL:-ok}" in
  ok) [[ "$*" == */server/info* ]] && printf '{"data":{"detected_imessage":"a@b.com"}}\\n200' || printf '{"data":"pong"}\\n200' ;;
  loggedout) [[ "$*" == */server/info* ]] && printf '{"data":{"detected_imessage":null}}\\n200' || printf '{"data":"pong"}\\n200' ;;
  401) printf '{"status":401}\\n401' ;;
  down) exit 7 ;;
esac""",
    "ss": """#!/usr/bin/env bash
[[ "${STUB_SS:-vm}" == vm ]] && echo "LISTEN 0 128 127.0.0.1:1234 0.0.0.0:* users:((\\"qemu\\",pid=${STUB_VM_PID:-0},fd=9))" || echo 'LISTEN 0 128 127.0.0.1:1234 0.0.0.0:* users:(("nginx",pid=999999,fd=3))'""",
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

    def test_cli_help_watch_dry_run_and_user_timer_enable_disable(self):
        self.assertEqual(self.run_rec("--help")[0].returncode, 0)
        self.assertEqual(self.run_rec("watch", "--max-runs", "1", "--dry-run")[0].returncode, 0)
        self.assertEqual(self.run_rec("enable", "--interval", "90")[0].returncode, 0)
        udir = self.root / "xdg" / "systemd" / "user"
        self.assertTrue((udir / "imessage-box-recover.timer").is_file() and (udir / "imessage-box-recover.service").is_file())
        self.assertIn("enabled, active", self.run_rec("status")[0].stdout)
        self.assertEqual(self.run_rec("disable")[0].returncode, 0)
        self.assertFalse((udir / "imessage-box-recover.timer").exists())


if __name__ == "__main__":
    unittest.main()
