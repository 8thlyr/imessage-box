#!/usr/bin/env python3
"""Behavioral tests for doctor.sh using isolated stub CLI fixtures."""
import json, os, shutil, subprocess, tempfile, unittest
from pathlib import Path

DOCTOR = str(Path(__file__).resolve().parent.parent / "doctor.sh")


def write_exe(path, body):
    Path(path).write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8"); os.chmod(path, 0o755)
def status_json(**kw):
    d = {
        "schema": 1, "exit_code": 0, "vnc": {"enabled": False}, "service": {"active": True, "enabled": True},
        "vm": {"running": True, "pid": 4242, "uptime": "01:02:03", "rss_mb": 2048, "cpu_percent": 3.5, "cpu_sample": "average"},
        "disk": {"overlay_bytes": 536870912, "base_bytes": 11811160064},
        "bluebubbles": {"installed": True, "reachable": True, "version": "1.9.12", "os_version": "13.7.8",
                        "private_api": True, "helper_connected": True, "signed_in": True},
    }
    for k, v in kw.items():
        if isinstance(v, dict) and isinstance(d.get(k), dict): d[k].update(v)
        else: d[k] = v
    return json.dumps(d)
def fixture(tmp, st_json, free_gb=8, ssh_rc=0, ss_body=None, ip_ok=True, devs='"isa-applesmc" "vmware-svga" "nvme"'):
    root = Path(tmp)
    b, state, home = root / "bin", root / "state", root / "home"
    b.mkdir(parents=True); home.mkdir(parents=True)
    kvm, cpu, msr = root / "kvm", root / "cpuinfo", root / "msr"
    kvm.write_text("", encoding="utf-8"); cpu.write_text("flags\t: fpu vmx avx2\n", encoding="utf-8"); msr.write_text("Y\n", encoding="utf-8")
    st, inst = root / "status.sh", root / "install.sh"
    write_exe(st, f"printf '%s\\n' '{st_json}'\n")
    write_exe(inst, f'touch "{root}/install.called"\necho "00:00:00 WARN: /dev/kvm is missing" >&2\nexit 1\n')
    for name, body in (
        ("qemu-system-x86_64", f"printf '%s\\n' '{devs}'\n"), ("qemu-img", "exit 0\n"), ("curl", "exit 0\n"), ("systemctl", "exit 1\n"),
        ("df", f'printf "FS 1K Used Avail Cap Mnt\\n/dev/x 10 5 {free_gb * 1048576} 50%% /\\n"\n'),
        ("ip", 'echo "1: lo inet 127.0.0.1/8"\n' if ip_ok else "exit 0\n"),
        ("ss", ss_body or 'printf "LISTEN 0 1 127.0.0.1:1234 0.0.0.0:* users:((\\"q\\",pid=4242,fd=1))\\nLISTEN 0 1 127.0.0.1:2222 0.0.0.0:* users:((\\"q\\",pid=4242,fd=2))\\n"\n'),
        ("ssh", f'printf "%s\\n" "$@" > "{root}/ssh.argv"\nexit {ssh_rc}\n'),
    ):
        write_exe(b / name, body)
    return {
        **os.environ, "HOME": str(home), "PATH": f"{b}:{os.environ['PATH']}", "VM_NAME": "doc-test",
        "BOX_CONF": str(root / "no-box.conf"), "STATE_DIR": str(state),
        "DOCTOR_STATUS_SH": str(st), "DOCTOR_INSTALL_SH": str(inst), "DOCTOR_SSH_TIMEOUT": "2",
        "DOCTOR_KVM_DEV": str(kvm), "DOCTOR_CPUINFO": str(cpu), "DOCTOR_KVM_IGNORE_MSRS": str(msr),
    }, state, home
class TestDoctor(unittest.TestCase):
    def test_help_and_unknown_option(self):
        self.assertEqual(subprocess.run([DOCTOR, "--help"], capture_output=True, text=True).returncode, 0)
        bad = subprocess.run([DOCTOR, "--bogus"], capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0); self.assertIn("unknown option", bad.stderr)

    def test_uninstalled_reuses_install_check_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = status_json(vm={"running": False, "pid": None}, disk={"overlay_bytes": None, "base_bytes": None},
                            bluebubbles={"installed": False, "reachable": False, "signed_in": None}, exit_code=1)
            env, state, _ = fixture(tmp, p)
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            self.assertTrue((Path(tmp) / "install.called").exists()); self.assertFalse(state.exists())
            self.assertIn("/dev/kvm is missing", r.stdout)

    def test_installed_healthy_skips_install_check_no_secrets_no_known_hosts(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, state, home = fixture(tmp, status_json(), free_gb=8)
            for s in ("progress", "secrets", "vm"): (state / s).mkdir(parents=True)
            for f in ("progress/firstboot", "progress/snapshot", "vm/disk.qcow2"): (state / f).write_text("", encoding="utf-8")
            key = state / "secrets/guest_ssh_ed25519"
            key.write_text("PRIV_KEY_SECRET\n", encoding="utf-8"); os.chmod(key, 0o600)
            (state / "secrets/bluebubbles-password").write_text("BB_SECRET_PW\n", encoding="utf-8")
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertFalse((Path(tmp) / "install.called").exists())
            for sec in ("BB_SECRET_PW", "PRIV_KEY_SECRET"): self.assertNotIn(sec, r.stdout + r.stderr)
            self.assertFalse((state / "secrets/guest_known_hosts").exists())
            self.assertFalse((home / ".ssh/known_hosts").exists())
            argv = (Path(tmp) / "ssh.argv").read_text(encoding="utf-8")
            self.assertIn(f"UserKnownHostsFile={state}/secrets/guest_known_hosts", argv)
            self.assertIn("StrictHostKeyChecking=yes", argv)
    def test_degraded_sign_in_and_private_helper_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = status_json(bluebubbles={"signed_in": False, "private_api": True, "helper_connected": False}, exit_code=2)
            env, state, _ = fixture(tmp, p)
            (state / "secrets").mkdir(parents=True)
            key = state / "secrets/guest_ssh_ed25519"; key.write_text("", encoding="utf-8"); os.chmod(key, 0o600)
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("./signin.sh", r.stdout); self.assertIn("./vm.sh private-api on", r.stdout)

    def test_incomplete_install_redacts_events_and_tolerates_missing_deps(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = status_json(vm={"running": False, "pid": None}, bluebubbles={"installed": False, "reachable": False, "signed_in": None}, exit_code=1)
            env, state, _ = fixture(tmp, p, devs='"vmware-svga"')
            (state / "progress").mkdir(parents=True); (state / "logs").mkdir(parents=True)
            for f in ("progress/vm-built", "progress/stage1-started"): (state / f).write_text("", encoding="utf-8")
            (state / "logs/guest-events.log").write_text("2026-12-20T10:00:00 stage1-error erase failed token=SECRET_TOK alice@example.com\n", encoding="utf-8")
            mb = Path(tmp) / "minbin"; mb.mkdir()
            for c in ("bash", "sh", "env", "uname", "grep", "awk", "sed", "tr", "cat", "cut", "head", "tail", "stat", "dirname", "basename", "id", "date", "du"):
                s = shutil.which(c)
                if s: (mb / c).symlink_to(s)
            for c in ("qemu-system-x86_64", "qemu-img", "curl", "df"): (mb / c).symlink_to(Path(tmp) / "bin" / c)
            env["PATH"] = str(mb)
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            for m in ("stage1-error", "isa-applesmc", "python3"): self.assertIn(m, r.stdout)
            for sec in ("SECRET_TOK", "alice@example.com"): self.assertNotIn(sec, r.stdout + r.stderr)

    def test_stopped_conflicts_and_running_ssh_api_disk_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = status_json(vm={"running": False, "pid": None}, service={"active": False, "enabled": False},
                             bluebubbles={"reachable": False, "signed_in": None}, exit_code=1)
            env, state, _ = fixture(tmp, p1, ip_ok=False, ss_body='echo "LISTEN 0 1 0.0.0.0:1234 0.0.0.0:*"\n')
            (state / "progress").mkdir(parents=True); (state / "progress/firstboot").write_text("", encoding="utf-8")
            conf = Path(tmp) / "box.conf"; conf.write_text("BIND_ADDR=203.0.113.5\nBB_PORT=1234\nSSH_PORT=2222\n", encoding="utf-8")
            env["BOX_CONF"] = str(conf)
            r1 = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r1.returncode, 1)
            for m in ("not on any local interface", "already in use", "./vm.sh start"): self.assertIn(m, r1.stdout)
            p2 = status_json(bluebubbles={"reachable": False, "signed_in": None}, exit_code=1)
            env2, st2, _ = fixture(Path(tmp) / "run", p2, free_gb=1, ssh_rc=255)
            (st2 / "secrets").mkdir(parents=True)
            key = st2 / "secrets/guest_ssh_ed25519"; key.write_text("", encoding="utf-8"); os.chmod(key, 0o600)
            r2 = subprocess.run([DOCTOR], env=env2, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 1)
            for m in ("only 1 GB free", "guest-ssh", "not responding"): self.assertIn(m, r2.stdout)

    def test_paths_with_spaces_bad_status_no_cascade_and_invalid_ports(self):
        with tempfile.TemporaryDirectory(prefix="doctor space ") as tmp:
            root = Path(tmp) / "my box dir"
            env, state, _ = fixture(root, status_json(), free_gb=8)
            for s in ("progress", "secrets", "vm"): (state / s).mkdir(parents=True)
            for f in ("progress/firstboot", "progress/snapshot", "vm/disk.qcow2"): (state / f).write_text("", encoding="utf-8")
            key = state / "secrets/guest_ssh_ed25519"; key.write_text("", encoding="utf-8"); os.chmod(key, 0o600)
            (state / "secrets/bluebubbles-password").write_text("PW\n", encoding="utf-8")
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            argv = (root / "ssh.argv").read_text(encoding="utf-8")
            self.assertIn(f'UserKnownHostsFile="{state}/secrets/guest_known_hosts"', argv)

            # When status.sh fails, doctor must not fabricate "VM not running" or "password file missing".
            bad_st = root / "bad-status.sh"
            write_exe(bad_st, "echo 'corrupt'\nexit 1\n")
            r_bad = subprocess.run([DOCTOR], env={**env, "DOCTOR_STATUS_SH": str(bad_st)}, capture_output=True, text=True)
            self.assertEqual(r_bad.returncode, 1)
            self.assertIn("could not read box status", r_bad.stdout)
            self.assertNotIn("BlueBubbles password file missing", r_bad.stdout)
            self.assertNotIn("[FAIL] vm", r_bad.stdout)

            # Invalid ports in box.conf must fail config and never emit "[PASS] ports ... (notaport ...)".
            p_down = status_json(vm={"running": False, "pid": None}, service={"active": False, "enabled": False},
                                 bluebubbles={"reachable": False, "signed_in": None}, exit_code=1)
            write_exe(root / "status.sh", f"printf '%s\\n' '{p_down}'\n")
            conf = root / "my box.conf"
            conf.write_text(f'STATE_DIR="{state}"\nBB_PORT=notaport\nSSH_PORT=badport\nVNC_PORT=99999\n', encoding="utf-8")
            r_cfg = subprocess.run([DOCTOR], env={**env, "BOX_CONF": str(conf)}, capture_output=True, text=True)
            self.assertEqual(r_cfg.returncode, 1)
            self.assertIn("[FAIL] config", r_cfg.stdout)
            self.assertNotIn("[PASS] ports", r_cfg.stdout)
            self.assertNotIn("notaport", "\n".join(l for l in r_cfg.stdout.splitlines() if "ports" in l))

    def test_redacts_bearer_uri_creds_and_osc_escapes_in_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = status_json(vm={"running": False, "pid": None}, bluebubbles={"installed": False, "reachable": False, "signed_in": None}, exit_code=1)
            env, state, _ = fixture(tmp, p)
            (state / "progress").mkdir(parents=True); (state / "logs").mkdir(parents=True)
            for f in ("progress/vm-built", "progress/stage1-started"): (state / f).write_text("", encoding="utf-8")
            cases = [
                ("Authorization: Bearer BEARER_TOK_1 api_key=API_KEY_2 passwd=PW_3 pw=PW_4",
                 ("BEARER_TOK_1", "API_KEY_2", "PW_3", "PW_4")),
                ("curl -u admin:BASIC_5 ssh://u:SSH_6@10.0.0.1 X-Api-Key: HDR_7",
                 ("BASIC_5", "SSH_6", "HDR_7")),
                ("msg \x1b]0;OSC_TITLE_8\x07 and \x1b[31mRED\x1b[0m\x07",
                 ("OSC_TITLE_8", "\x1b", "\x07")),
            ]
            for payload, forbidden in cases:
                (state / "logs/guest-events.log").write_text(f"2026-12-21T01:00:00 stage1-error {payload}\n", encoding="utf-8")
                r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 1)
                self.assertIn("stage1-error", r.stdout)
                for sec in forbidden:
                    self.assertNotIn(sec, r.stdout + r.stderr)
if __name__ == "__main__": unittest.main()
