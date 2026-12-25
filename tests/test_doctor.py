#!/usr/bin/env python3
"""Behavioral tests for doctor.sh using isolated stub CLI fixtures."""
import json, os, subprocess, tempfile, unittest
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
    kvm, cpu, msr, rep = root / "kvm", root / "cpuinfo", root / "msr", root / "report-msrs"
    kvm.write_text("", encoding="utf-8"); cpu.write_text("flags\t: fpu vmx avx2\n", encoding="utf-8")
    msr.write_text("Y\n", encoding="utf-8"); rep.write_text("N\n", encoding="utf-8")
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
        "DOCTOR_KVM_REPORT_MSRS": str(rep),
    }, state, home
class TestDoctor(unittest.TestCase):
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
            payload = (
                "Authorization: Bearer BEARER_TOK_1 api_key=API_KEY_2 pw=PW_3 "
                "curl -u admin:BASIC_4 ssh://u:SSH_5@h X-Api-Key: HDR_6 "
                "msg \x1b]0;OSC_TITLE_7\x07 \x1b[31mRED\x1b[0m\x07"
            )
            (state / "logs/guest-events.log").write_text(
                f"2026-12-21T01:00:00 stage1-error {payload}\n", encoding="utf-8")
            r = subprocess.run([DOCTOR], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            self.assertIn("stage1-error", r.stdout)
            for sec in ("BEARER_TOK_1", "API_KEY_2", "PW_3", "BASIC_4", "SSH_5", "HDR_6",
                        "OSC_TITLE_7", "\x1b", "\x07"):
                self.assertNotIn(sec, r.stdout + r.stderr)


if __name__ == "__main__": unittest.main()
